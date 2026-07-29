#!/usr/bin/env python3
"""Validador de archivos clave para el post-procesamiento del clasificador.

Verifica que los siguientes módulos existan y cumplan el contrato esperado
antes de promover el código a otra rama / repositorio:

  1. orchestrator.rules           → API pública (entradas de los dos
                                    pipelines) + funciones-regla en sus
                                    módulos, enchufadas a _RULES_PIPELINE.
  2. orchestrator.data.response   → SYSTEM_PROMPT + builders críticos
                                    (incluye apertura literal de
                                    CONTRIBUCIÓN GRUPAL).

Exit codes:
    0 → todo OK
    1 → falta uno o más símbolos / anclas
    2 → error inesperado al importar
"""
from __future__ import annotations

import argparse
import importlib
import inspect
import json
import sys
from dataclasses import dataclass, field
from typing import List


# ---------------------------------------------------------------------------
# Contratos
# ---------------------------------------------------------------------------

POST_CLASSIFIER_SYMBOLS = [
    # API pública de orchestrator.rules
    "ResolvedEntities",
    "apply_business_rules",
    "resolve_entities",
    "apply_entity_rules",
    "coerce_req_form_from_period_and_frequency",
    "HeadContext",
]

# Funciones-regla del pipeline de datos (módulo → símbolos). El ORDEN de
# ejecución lo pinnea tests/test_rules_pipeline_order.py; acá solo se valida
# que las reglas existan y sigan enchufadas a _RULES_PIPELINE.
RULES_MODULES = {
    "orchestrator.rules.calc_mode": [
        "detect_share_intent",           # CAT10
        "natural_freq_is_prev_period",   # CAT02
        "sa_implies_prev_period",        # CAT02
        "default_yoy",                   # CAT14
    ],
    "orchestrator.rules.indicator": [
        "imacec_force_monthly",          # CAT03
        "pib_monthly_to_quarterly",      # CAT04
        "disambiguate_growth_to_pib",    # CAT15
        "pib_annual_horizon",            # CAT16
    ],
    "orchestrator.rules.activity": [
        "contribution_force_general",    # CAT01
        "contribution_demanda_interna",  # CAT01
        "imacec_default_activity",       # CAT07
    ],
    "orchestrator.rules.prices": ["assign_price"],                # CAT09
    "orchestrator.rules.regional": [
        "pib_regional_ranking",          # CAT17
        "antartica_standalone",          # CAT12
    ],
    "orchestrator.rules.historical": ["apply_historical_floor"],  # CAT13
    "orchestrator.rules.catalog_overrides": [
        "per_capita_cuadro",             # CAT19
        "ahorro_externo_cuadro",         # CAT20
    ],
}

RESPONSE_SYMBOLS = [
    "SYSTEM_PROMPT",
    "stream_data_response",
    "handle_tool_call",
    "format_period_labels",
]

SYSTEM_PROMPT_ANCHORS = [
    "ORDEN DEL PRIMER ENUNCIADO",
    "ESTRUCTURA OBLIGATORIA DE RESPUESTA",
    "REGLA DE CONTRIBUCIONES",
    "FORMATO NUMÉRICO ESPAÑOL",
    "FORMATO NEGRITA OBLIGATORIO",
    "PRIORIZACIÓN DE MÉTRICAS",
]

POLARITY_BUILDER_NAME = "_build_contribution_ranking_polarity_instruction"
POLARITY_ANCHORS = [
    "APERTURA LITERAL OBLIGATORIA",
    "REGLA DE PUREZA DE SIGNO POR GRUPO",
    "REGLA DE TOP-",
    "polaridad cruzada",
]


# ---------------------------------------------------------------------------
# Resultados
# ---------------------------------------------------------------------------

@dataclass
class ModuleResult:
    name: str
    ok: bool = True
    missing_symbols: List[str] = field(default_factory=list)
    missing_anchors: List[str] = field(default_factory=list)
    error: str = ""

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "ok": self.ok,
            "missing_symbols": self.missing_symbols,
            "missing_anchors": self.missing_anchors,
            "error": self.error,
        }


def _check_symbols(mod, symbols: List[str]) -> List[str]:
    return [s for s in symbols if not hasattr(mod, s)]


def _check_post_classifier() -> ModuleResult:
    res = ModuleResult(name="orchestrator.rules")
    try:
        mod = importlib.import_module("orchestrator.rules")
    except Exception as exc:  # pragma: no cover
        res.ok = False
        res.error = f"import error: {exc}"
        return res

    res.missing_symbols = _check_symbols(mod, POST_CLASSIFIER_SYMBOLS)

    # Funciones-regla en sus módulos + enchufadas al pipeline.
    pipeline_rules = set()
    try:
        pipeline_mod = importlib.import_module("orchestrator.rules.pipeline")
        pipeline_rules = {
            getattr(r, "__qualname__", str(r))
            for r in getattr(pipeline_mod, "_RULES_PIPELINE", [])
        }
    except Exception as exc:  # pragma: no cover
        res.error = f"import error (pipeline): {exc}"

    for mod_name, symbols in RULES_MODULES.items():
        try:
            rules_mod = importlib.import_module(mod_name)
        except Exception as exc:
            res.missing_symbols.append(f"{mod_name} (import error: {exc})")
            continue
        for sym in symbols:
            if not hasattr(rules_mod, sym):
                res.missing_symbols.append(f"{mod_name}.{sym}")
            elif sym not in pipeline_rules:
                res.missing_anchors.append(
                    f"{sym} no está enchufada a _RULES_PIPELINE"
                )

    res.ok = not res.missing_symbols and not res.missing_anchors
    return res


def _check_response() -> ModuleResult:
    res = ModuleResult(name="orchestrator.data.response")
    try:
        mod = importlib.import_module("orchestrator.data.response")
    except Exception as exc:
        res.ok = False
        res.error = f"import error: {exc}"
        return res

    res.missing_symbols = _check_symbols(mod, RESPONSE_SYMBOLS)

    sp = getattr(mod, "SYSTEM_PROMPT", "") or ""
    for anchor in SYSTEM_PROMPT_ANCHORS:
        if anchor not in sp:
            res.missing_anchors.append(f"SYSTEM_PROMPT no contiene: {anchor!r}")

    polarity = getattr(mod, POLARITY_BUILDER_NAME, None)
    if polarity is None:
        res.missing_symbols.append(POLARITY_BUILDER_NAME)
    else:
        try:
            src = inspect.getsource(polarity)
        except Exception as exc:  # pragma: no cover
            res.missing_anchors.append(f"no se pudo leer source de {POLARITY_BUILDER_NAME}: {exc}")
            src = ""
        for anchor in POLARITY_ANCHORS:
            if anchor not in src:
                res.missing_anchors.append(
                    f"{POLARITY_BUILDER_NAME} no contiene: {anchor!r}"
                )

    res.ok = not res.missing_symbols and not res.missing_anchors
    return res


# ---------------------------------------------------------------------------
# Pretty print
# ---------------------------------------------------------------------------

def _print_human(results: List[ModuleResult]) -> None:
    ok_count = sum(1 for r in results if r.ok)
    print(f"\n=== Validación de archivos post-clasificador ===")
    print(f"Módulos OK: {ok_count}/{len(results)}\n")
    for r in results:
        status = "OK " if r.ok else "FAIL"
        print(f"[{status}] {r.name}")
        if r.error:
            print(f"       error: {r.error}")
        for s in r.missing_symbols:
            print(f"       · símbolo faltante: {s}")
        for a in r.missing_anchors:
            print(f"       · ancla faltante:   {a}")
    print()


def _print_json(results: List[ModuleResult]) -> None:
    payload = {
        "ok": all(r.ok for r in results),
        "modules": [r.to_dict() for r in results],
    }
    print(json.dumps(payload, indent=2, ensure_ascii=False))


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="Salida JSON")
    args = parser.parse_args()

    try:
        results = [
            _check_post_classifier(),
            _check_response(),
        ]
    except Exception as exc:  # pragma: no cover
        print(f"ERROR INESPERADO: {exc}", file=sys.stderr)
        return 2

    if args.json:
        _print_json(results)
    else:
        _print_human(results)

    return 0 if all(r.ok for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
