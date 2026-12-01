"""PLAN_TRASPASO_PROD: tras consolidar módulos, todos los imports (también los perezosos dentro de funciones)
deben resolver. La suite no construía el grafo completo y un `from .stages import` quedó roto."""
import ast
import importlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PKGS = ("orchestrator", "backend", "rules", "usrfb")


def _imports():
    for base in PKGS:
        for path in (ROOT / base).rglob("*.py"):
            if "data_store" in path.parts:
                continue
            rel = path.relative_to(ROOT)
            pkg = ".".join(rel.with_suffix("").parts[:-1] if rel.name != "__init__.py" else rel.parts[:-1])
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
                if isinstance(node, ast.ImportFrom) and (node.level or (node.module or "").split(".")[0] in PKGS):
                    if node.level:
                        parts = pkg.split(".")
                        base_mod = ".".join(parts[: len(parts) - (node.level - 1)] + ([node.module] if node.module else []))
                    else:
                        base_mod = node.module
                    yield str(rel), node.lineno, base_mod, [a.name for a in node.names]


@pytest.mark.parametrize("rel,line,mod,names", list(_imports()))
def test_import_resuelve(rel, line, mod, names):
    try:
        module = importlib.import_module(mod)
    except ModuleNotFoundError as exc:
        if (exc.name or "").split(".")[0] in PKGS:
            raise                                   # un módulo propio que no existe: error real
        pytest.skip(f"dependencia opcional no instalada: {exc.name}")   # p. ej. torch para jointbert
    for name in names:
        if name == "*":
            continue
        if not hasattr(module, name):
            importlib.import_module(f"{mod}.{name}")   # submódulo


def test_el_grafo_se_construye():
    from orchestrator.graph.agent_graph import build_graph

    assert build_graph() is not None
