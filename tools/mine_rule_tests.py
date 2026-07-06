#!/usr/bin/env python3
"""Mina los tests de reglas para construir un dataset etiquetado (fine-tuning + regresión).

Contexto
--------
El plan ``docs/PLAN_CLASIFICADOR_Y_REGLAS.md`` propone mover "percepción" del
lenguaje desde regex/heurísticas en ``orchestrator/rules/`` hacia heads del
clasificador (JointBERT multi-head, repo ``intent-api``). Cada
``tests/test_rule*`` —y varios otros tests— contiene pares (pregunta →
entidades/calc_mode esperados) curados a mano: son un dataset etiquetado listo.

Este script los **extrae estáticamente** (AST, sin importar ni ejecutar los
módulos de test → determinista y sin dependencias del entorno) y los emite como
JSONL, más un resumen por head/fuente para priorizar el etiquetado.

Tres extractores
----------------
1. ``resolved_entities`` — ``ResolvedEntities(question=..., <inputs>)`` + los
   ``assert ent.<attr> == <const>`` hermanos en la misma función de test.
   Produce: text + inputs (lo que entrega hoy el clasificador) + expected (lo
   que la regla deja tras post-procesar). El "expected" es la etiqueta objetivo
   que el head debería predecir directamente.
2. ``string_list`` — listas/sets/tuplas de strings asignadas a un nombre
   ALL_CAPS (p. ej. ``OUT_OF_SCOPE_QUESTIONS``). Se etiquetan con
   ``VAR_LABEL_MAP``; las no mapeadas se emiten con ``head=None`` para etiquetar
   después.
3. ``parametrize`` — listas de strings inline en
   ``@pytest.mark.parametrize("question", [...])``.

Limitación conocida
-------------------
Las listas **generadas en runtime** (``_gen(prefixes, cores, suffixes)`` en
``test_prev_period_200_variants.py``) NO se capturan por AST estático. Usa
``--import-modules`` para importarlas (requiere el entorno del proyecto:
pytest + paquete ``orchestrator`` instalables).

Uso
---
    python tools/mine_rule_tests.py                 # resumen + escribe JSONL por defecto
    python tools/mine_rule_tests.py --out data.jsonl
    python tools/mine_rule_tests.py --head scope    # filtra por head objetivo
    python tools/mine_rule_tests.py --import-modules # incluye listas generadas
    python tools/mine_rule_tests.py --stats-only     # solo resumen, no escribe
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Optional

# ---------------------------------------------------------------------------
# Configuración
# ---------------------------------------------------------------------------

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
TESTS_DIR = os.path.join(REPO_ROOT, "tests")
DEFAULT_OUT = os.path.join(REPO_ROOT, "tools", "datasets", "rule_tests_mined.jsonl")

# Constructor objetivo del extractor 1.
ENTITIES_CTOR = "ResolvedEntities"

# Kwargs del constructor que contienen el TEXTO de la pregunta.
TEXT_KEYS = ("question", "text")

# Listas de strings etiquetadas a mano → (head objetivo, label).
# Cubre los corpus de scope/context ya curados en los tests.
VAR_LABEL_MAP: Dict[str, Dict[str, str]] = {
    "OUT_OF_SCOPE_QUESTIONS": {"head": "scope", "label": "out_of_scope"},
    "IN_SCOPE_QUESTIONS": {"head": "scope", "label": "in_scope"},
    "FOLLOWUP_QUESTIONS": {"head": "context", "label": "followup"},
}

# Mapa: atributo de ResolvedEntities → nombre del head/slot del clasificador.
# Solo se listan los atributos que son objetivo de migración (percepción).
# Los atributos de política dura (price, hist, period_ent reescrito, ...) se
# incluyen en "expected" pero NO se mapean a un head (no se mueven al modelo).
ATTR_TO_HEAD: Dict[str, str] = {
    "calc_mode_cls": "calc_mode",
    "intent_cls": "intent",
    "indicator_ent": "indicator",
    "frequency_ent": "frequency",
    "region_cls": "region",
    "activity_cls": "activity",
    "investment_cls": "investment",
    "req_form_cls": "req_form",
    "seasonality_ent": "seasonality",
    "date_direction": "temporal_direction",
    "price_ent": "price",  # NER price
}


# ---------------------------------------------------------------------------
# Modelo de registro
# ---------------------------------------------------------------------------


@dataclass
class Record:
    text: str
    extractor: str                       # resolved_entities | string_list | parametrize
    source: str                          # ruta relativa del test
    test: Optional[str] = None           # función de test (si aplica)
    var: Optional[str] = None            # nombre de la lista (si aplica)
    inputs: Dict[str, Any] = field(default_factory=dict)   # lo que entrega el clasificador hoy
    expected: Dict[str, Any] = field(default_factory=dict)  # lo que deja la regla (etiqueta objetivo)
    heads: List[str] = field(default_factory=list)          # heads objetivo derivados

    def to_json(self) -> Dict[str, Any]:
        d = asdict(self)
        return {k: v for k, v in d.items() if v not in (None, {}, [])}


# ---------------------------------------------------------------------------
# Helpers AST
# ---------------------------------------------------------------------------


def _const(node: ast.AST) -> Any:
    """Devuelve el valor de un literal soportado, o ``_UNSUPPORTED``."""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        out = []
        for elt in node.elts:
            v = _const(elt)
            if v is _UNSUPPORTED:
                return _UNSUPPORTED
            out.append(v)
        return out
    # ast.Name como None/True/False ya cae en Constant en py>=3.8
    return _UNSUPPORTED


_UNSUPPORTED = object()


def _string_list(node: ast.AST) -> Optional[List[str]]:
    """Si node es una lista/tupla/set SOLO de strings, la devuelve; si no, None."""
    if not isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return None
    out: List[str] = []
    for elt in node.elts:
        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
            out.append(elt.value)
        else:
            return None
    return out or None


def _assign_targets(node: ast.AST) -> List[str]:
    names: List[str] = []
    if isinstance(node, ast.Assign):
        for t in node.targets:
            if isinstance(t, ast.Name):
                names.append(t.id)
    elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        names.append(node.target.id)
    return names


def _heads_for(expected: Dict[str, Any]) -> List[str]:
    heads = []
    for attr in expected:
        head = ATTR_TO_HEAD.get(attr)
        if head and head not in heads:
            heads.append(head)
    return heads


# ---------------------------------------------------------------------------
# Extractor 1 — ResolvedEntities(...) + asserts hermanos
# ---------------------------------------------------------------------------


def _extract_resolved_entities(tree: ast.AST, rel: str) -> List[Record]:
    records: List[Record] = []
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef):
            continue

        # 1. Encontrar la construcción `ent = ResolvedEntities(...)`.
        ctor_var: Optional[str] = None
        inputs: Dict[str, Any] = {}
        text: Optional[str] = None
        for stmt in ast.walk(fn):
            if not isinstance(stmt, ast.Assign):
                continue
            call = stmt.value
            if not (isinstance(call, ast.Call) and _callee_name(call.func) == ENTITIES_CTOR):
                continue
            targets = _assign_targets(stmt)
            ctor_var = targets[0] if targets else "ent"
            for kw in call.keywords:
                if kw.arg is None:
                    continue
                val = _const(kw.value)
                if val is _UNSUPPORTED:
                    continue
                if kw.arg in TEXT_KEYS and isinstance(val, str):
                    text = val
                else:
                    inputs[kw.arg] = val
            break  # un constructor por función (asunción válida en estos tests)

        if not text:
            continue  # sin texto no sirve para un dataset texto→label

        # 2. Recolectar `assert ent.<attr> == <const>` en la función.
        expected: Dict[str, Any] = {}
        for a in ast.walk(fn):
            if not isinstance(a, ast.Assert):
                continue
            cmp = a.test
            if not (isinstance(cmp, ast.Compare) and len(cmp.ops) == 1
                    and isinstance(cmp.ops[0], ast.Eq)):
                continue
            left = cmp.left
            if not (isinstance(left, ast.Attribute)
                    and isinstance(left.value, ast.Name)
                    and left.value.id == ctor_var):
                continue
            val = _const(cmp.comparators[0])
            if val is _UNSUPPORTED:
                continue
            # Solo asserts de igualdad-positiva (== valor concreto). Los
            # `assert ent.x is None` se omiten (no aportan etiqueta positiva).
            if val is None:
                continue
            expected[left.attr] = val

        if not expected:
            continue

        records.append(Record(
            text=text,
            extractor="resolved_entities",
            source=rel,
            test=fn.name,
            inputs=inputs,
            expected=expected,
            heads=_heads_for(expected),
        ))
    return records


def _callee_name(func: ast.AST) -> Optional[str]:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


# ---------------------------------------------------------------------------
# Extractor 2 — listas de strings ALL_CAPS asignadas a un nombre
# ---------------------------------------------------------------------------


def _extract_string_lists(tree: ast.AST, rel: str) -> List[Record]:
    records: List[Record] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        value = node.value
        names = _assign_targets(node)
        if not names or value is None:
            continue
        strings = _string_list(value)
        if not strings:
            continue
        for var in names:
            mapping = VAR_LABEL_MAP.get(var)
            head = mapping["head"] if mapping else None
            expected = {mapping["head"]: mapping["label"]} if mapping else {}
            for s in strings:
                records.append(Record(
                    text=s,
                    extractor="string_list",
                    source=rel,
                    var=var,
                    expected=expected,
                    heads=[head] if head else [],
                ))
    return records


# ---------------------------------------------------------------------------
# Extractor 3 — parametrize("name", [strings...])
# ---------------------------------------------------------------------------


def _extract_parametrize(tree: ast.AST, rel: str) -> List[Record]:
    records: List[Record] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and _callee_name(node.func) == "parametrize"):
            continue
        if len(node.args) < 2:
            continue
        param_name = _const(node.args[0])
        if not (isinstance(param_name, str) and param_name in TEXT_KEYS):
            continue
        strings = _string_list(node.args[1])
        if not strings:
            continue
        for s in strings:
            records.append(Record(
                text=s,
                extractor="parametrize",
                source=rel,
                var=param_name,
            ))
    return records


# ---------------------------------------------------------------------------
# Extractor opcional — importar módulos para capturar listas generadas
# ---------------------------------------------------------------------------


def _extract_runtime_lists(rel: str, abspath: str) -> List[Record]:
    """Importa el módulo de test y lee sus listas ALL_CAPS de strings a nivel
    de módulo (captura las generadas por ``_gen(...)``). Best-effort."""
    import importlib.util

    records: List[Record] = []
    modname = "minetmp_" + os.path.splitext(os.path.basename(rel))[0]
    try:
        spec = importlib.util.spec_from_file_location(modname, abspath)
        if spec is None or spec.loader is None:
            return records
        module = importlib.util.module_from_spec(spec)
        sys.modules[modname] = module
        spec.loader.exec_module(module)  # type: ignore[union-attr]
    except Exception as exc:  # pragma: no cover - entorno dependiente
        print(f"  [skip runtime] {rel}: {exc}", file=sys.stderr)
        return records

    for var in dir(module):
        if not var.isupper():
            continue
        value = getattr(module, var)
        if not (isinstance(value, (list, tuple)) and value
                and all(isinstance(x, str) for x in value)):
            continue
        mapping = VAR_LABEL_MAP.get(var)
        head = mapping["head"] if mapping else None
        expected = {mapping["head"]: mapping["label"]} if mapping else {}
        for s in value:
            records.append(Record(
                text=s,
                extractor="runtime_list",
                source=rel,
                var=var,
                expected=expected,
                heads=[head] if head else [],
            ))
    return records


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------


def mine_file(abspath: str, import_modules: bool) -> List[Record]:
    rel = os.path.relpath(abspath, REPO_ROOT).replace(os.sep, "/")
    with open(abspath, "r", encoding="utf-8") as f:
        src = f.read()
    try:
        tree = ast.parse(src, filename=abspath)
    except SyntaxError as exc:
        print(f"  [skip parse] {rel}: {exc}", file=sys.stderr)
        return []

    records: List[Record] = []
    records += _extract_resolved_entities(tree, rel)
    records += _extract_string_lists(tree, rel)
    records += _extract_parametrize(tree, rel)
    if import_modules:
        records += _extract_runtime_lists(rel, abspath)
    return records


def discover_tests(only_rule: bool) -> List[str]:
    out: List[str] = []
    for name in sorted(os.listdir(TESTS_DIR)):
        if not name.endswith(".py"):
            continue
        if not name.startswith("test_"):
            continue
        if only_rule and not name.startswith("test_rule"):
            continue
        out.append(os.path.join(TESTS_DIR, name))
    return out


def dedup(records: List[Record]) -> List[Record]:
    """Quita duplicados exactos (text + extractor + expected)."""
    seen = set()
    out: List[Record] = []
    for r in records:
        key = (r.text, r.extractor, json.dumps(r.expected, sort_keys=True, ensure_ascii=False))
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def print_summary(records: List[Record]) -> None:
    by_extractor = Counter(r.extractor for r in records)
    by_source = Counter(r.source for r in records)
    by_head: Counter = Counter()
    for r in records:
        for h in (r.heads or ["(sin head / por etiquetar)"]):
            by_head[h] += 1
    unique_texts = len({r.text for r in records})

    print("=" * 64)
    print(f"  Registros minados : {len(records)}")
    print(f"  Textos únicos     : {unique_texts}")
    print("-" * 64)
    print("  Por extractor:")
    for k, v in by_extractor.most_common():
        print(f"    {k:<22} {v:>5}")
    print("-" * 64)
    print("  Por head objetivo (label-objetivo para el clasificador):")
    for k, v in by_head.most_common():
        print(f"    {k:<28} {v:>5}")
    print("-" * 64)
    print("  Por archivo fuente:")
    for k, v in by_source.most_common():
        print(f"    {k:<46} {v:>5}")
    print("=" * 64)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=DEFAULT_OUT, help=f"ruta JSONL de salida (default: {DEFAULT_OUT})")
    ap.add_argument("--only-rule", action="store_true",
                    help="solo archivos test_rule*.py (default: todos los test_*.py)")
    ap.add_argument("--head", default=None,
                    help="filtra registros cuyo head objetivo == HEAD (p. ej. scope, calc_mode)")
    ap.add_argument("--import-modules", action="store_true",
                    help="importa los módulos para capturar listas generadas en runtime")
    ap.add_argument("--stats-only", action="store_true", help="no escribe JSONL, solo el resumen")
    args = ap.parse_args()

    files = discover_tests(only_rule=args.only_rule)
    if not files:
        print("No se encontraron tests.", file=sys.stderr)
        return 1

    all_records: List[Record] = []
    for path in files:
        all_records += mine_file(path, import_modules=args.import_modules)

    all_records = dedup(all_records)

    if args.head:
        all_records = [r for r in all_records if args.head in (r.heads or [])]

    print_summary(all_records)

    if not args.stats_only:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as f:
            for r in all_records:
                f.write(json.dumps(r.to_json(), ensure_ascii=False) + "\n")
        print(f"\n  -> {len(all_records)} registros escritos en {args.out}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
