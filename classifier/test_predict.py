"""
test_predict.py — Herramienta de diagnóstico del endpoint de clasificación.

Uso:
    python classifier/test_predict.py "Cual es el primer PIB de Chile"
    python classifier/test_predict.py                        # modo interactivo

El script:
    1. Llama al endpoint PREDICT_URL con la consulta.
    2. Imprime el JSON raw de la respuesta.
    3. Muestra las entidades sin normalizar (NER directo del modelo).
    4. Muestra las entidades normalizadas (post-procesadas por normalizer.py).
    5. Imprime una tabla resumen en la terminal con los valores por entidad.
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict, Optional

# ── Añadir raíz del proyecto al path ─────────────────────────────────────────
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

import urllib.request
import urllib.error

# El script corre en el host (no en Docker): usa 127.0.0.1 directamente.
# Puede sobreescribirse con la variable de entorno PREDICT_URL.
PREDICT_URL = os.getenv("PREDICT_URL", "http://127.0.0.1:8000/predict")

try:
    from orchestrator.normalizer.normalizer import normalize_entities
    _HAS_NORMALIZER = True
except ImportError:
    _HAS_NORMALIZER = False


# ══════════════════════════════════════════════════════════════════════════════
# Helpers de formato
# ══════════════════════════════════════════════════════════════════════════════

RESET  = "\033[0m"
BOLD   = "\033[1m"
CYAN   = "\033[96m"
YELLOW = "\033[93m"
GREEN  = "\033[92m"
RED    = "\033[91m"
DIM    = "\033[2m"


def _h(text: str, color: str = CYAN) -> str:
    return f"{BOLD}{color}{text}{RESET}"


def _val(v: Any) -> str:
    if v is None:
        return f"{DIM}—{RESET}"
    if isinstance(v, float):
        return f"{v:.4f}"
    return str(v)


def _col_width(rows: list[list[str]], idx: int, min_w: int = 0) -> int:
    return max(min_w, max(len(r[idx]) for r in rows))


def print_table(headers: list[str], rows: list[list[str]], title: str = "") -> None:
    if title:
        print(f"\n{_h(title)}")
    # strip ANSI para medir anchos reales
    import re
    _ansi = re.compile(r"\033\[[^m]*m")
    def _plain(s: str) -> str:
        return _ansi.sub("", s)

    col_widths = [
        max(len(headers[i]), max((len(_plain(r[i])) for r in rows), default=0))
        for i in range(len(headers))
    ]
    sep = "+" + "+".join("-" * (w + 2) for w in col_widths) + "+"
    def _row(cells: list[str], widths: list[int]) -> str:
        parts = []
        for cell, w in zip(cells, widths):
            pad = w - len(_plain(cell))
            parts.append(f" {cell}{' ' * pad} ")
        return "|" + "|".join(parts) + "|"

    print(sep)
    print(_row([f"{BOLD}{h}{RESET}" for h in headers], col_widths))
    print(sep)
    for row in rows:
        print(_row(row, col_widths))
    print(sep)


# ══════════════════════════════════════════════════════════════════════════════
# Llamada al endpoint
# ══════════════════════════════════════════════════════════════════════════════

def call_predict(query: str, url: str = PREDICT_URL, timeout: float = 15.0) -> Dict[str, Any]:
    payload = json.dumps({"text": query}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        detail = ""
        try:
            detail = err.read().decode("utf-8")
        except Exception:
            pass
        raise RuntimeError(f"HTTP {err.code}: {detail}") from err
    except urllib.error.URLError as err:
        raise RuntimeError(
            f"No se pudo conectar a {url}\n"
            f"  → Verifica que pibot_api esté corriendo (puerto 8000).\n"
            f"  → Error: {err}"
        ) from err

    return json.loads(body)


# ══════════════════════════════════════════════════════════════════════════════
# Extracción de campos del response
# ══════════════════════════════════════════════════════════════════════════════

def _get_intents(data: Dict[str, Any]) -> Dict[str, Any]:
    """Extrae el dict de intents desde cualquier nivel del response."""
    # Formato: data["intents"] o data["interpretation"]["intents"]
    if "intents" in data:
        return data["intents"] or {}
    interp = data.get("interpretation") or {}
    return interp.get("intents") or {}


def _get_entities_raw(data: Dict[str, Any]) -> Dict[str, Any]:
    """Entidades BIO/NER sin normalizar."""
    if "entities" in data:
        return data["entities"] or {}
    interp = data.get("interpretation") or {}
    return interp.get("entities") or {}


def _safe_label(d: Any) -> str:
    if isinstance(d, dict):
        return str(d.get("label") or d.get("value") or "—")
    return str(d) if d is not None else "—"


def _safe_conf(d: Any) -> str:
    if isinstance(d, dict):
        c = d.get("confidence")
        return f"{c:.4f}" if isinstance(c, (int, float)) else "—"
    return "—"


# ══════════════════════════════════════════════════════════════════════════════
# Main
# ══════════════════════════════════════════════════════════════════════════════

def run(query: str) -> None:
    print(f"\n{_h('═' * 60, CYAN)}")
    print(f"  {_h('PIBot Classifier Diagnostic', YELLOW)}")
    print(f"{_h('═' * 60, CYAN)}")
    print(f"  Query   : {BOLD}{query}{RESET}")
    print(f"  Endpoint: {DIM}{PREDICT_URL}{RESET}")
    print()

    # ── 1. Llamada al endpoint ────────────────────────────────────────────────
    print(_h("1. Llamando al endpoint...", GREEN))
    try:
        raw = call_predict(query)
    except RuntimeError as exc:
        print(f"{RED}ERROR:{RESET} {exc}")
        sys.exit(1)

    # ── 2. JSON raw ───────────────────────────────────────────────────────────
    print(f"\n{_h('2. Respuesta JSON completa', GREEN)}")
    print(json.dumps(raw, ensure_ascii=False, indent=2))

    # ── 3. Entidades sin normalizar ───────────────────────────────────────────
    entities_raw = _get_entities_raw(raw)
    slot_tags   = raw.get("slot_tags") or []
    words       = raw.get("words") or []

    print(f"\n{_h('3. Entidades NER (sin normalizar)', GREEN)}")
    ner_rows = []
    slot_entities_keys = ["indicator", "frequency", "period", "price", "seasonality",
                          "activity", "region", "investment"]
    for k in slot_entities_keys:
        v = entities_raw.get(k)
        ner_rows.append([
            f"{YELLOW}{k}{RESET}",
            _val(v) if v else f"{DIM}(no detectado){RESET}",
        ])

    print_table(["Entidad", "Valor raw"], ner_rows)

    if words and slot_tags:
        print(f"\n  {DIM}BIO tags por palabra:{RESET}")
        bio_rows = [[w, t] for w, t in zip(words, slot_tags)]
        print_table(["Palabra", "BIO tag"], bio_rows)

    # ── 4. Intent heads ───────────────────────────────────────────────────────
    intents = _get_intents(raw)
    print(f"\n{_h('4. Intent heads del clasificador', GREEN)}")
    intent_keys = ["calc_mode", "req_form", "activity", "region", "investment"]
    intent_rows = []
    for k in intent_keys:
        payload = intents.get(k)
        lbl  = _safe_label(payload)
        conf = _safe_conf(payload)
        color = GREEN if lbl not in ("—", "none", "latest") else YELLOW
        if k == "req_form":
            color = GREEN if lbl == "earliest" else RED
        intent_rows.append([
            f"{YELLOW}{k}{RESET}",
            f"{color}{lbl}{RESET}",
            conf,
        ])
    # Router intent si existe
    routing = raw.get("routing") or {}
    if routing:
        ri = routing.get("intent") or {}
        rm = routing.get("macro") or {}
        intent_rows.append([
            f"{YELLOW}routing.intent{RESET}",
            f"{_safe_label(ri)}", _safe_conf(ri),
        ])
        intent_rows.append([
            f"{YELLOW}routing.macro{RESET}",
            f"{_safe_label(rm)}", _safe_conf(rm),
        ])

    print_table(["Head", "Label predicho", "Confianza"], intent_rows)

    # ── 5. Normalización ──────────────────────────────────────────────────────
    print(f"\n{_h('5. Entidades normalizadas', GREEN)}")
    if not _HAS_NORMALIZER:
        print(f"  {DIM}(normalizer no disponible — ejecuta desde raíz del proyecto){RESET}")
    else:
        req_form_label = _safe_label(intents.get("req_form"))
        calc_mode_label = _safe_label(intents.get("calc_mode"))
        try:
            normalized = normalize_entities(
                entities=entities_raw,
                calc_mode=calc_mode_label if calc_mode_label != "—" else None,
                req_form=req_form_label if req_form_label != "—" else None,
            )
        except Exception as exc:
            print(f"  {RED}Error al normalizar: {exc}{RESET}")
            normalized = {}

        norm_rows = []
        norm_keys = ["indicator", "frequency", "period", "price", "seasonality",
                     "activity", "region", "investment", "calc_mode"]
        for k in norm_keys:
            v = normalized.get(k)
            raw_v = entities_raw.get(k)
            changed = (v != raw_v) and v is not None
            marker = f" {GREEN}↑{RESET}" if changed else ""
            norm_rows.append([
                f"{YELLOW}{k}{RESET}",
                _val(raw_v),
                f"{_val(v)}{marker}",
            ])

        print_table(["Entidad", "Raw", "Normalizado (↑=cambió)"], norm_rows)

    # ── 6. Tabla resumen final ────────────────────────────────────────────────
    print(f"\n{_h('6. RESUMEN — Lo que ve Rule13 (post-clasificación)', YELLOW)}")
    req_form_val  = _safe_label(intents.get("req_form"))
    calc_mode_val = _safe_label(intents.get("calc_mode"))

    normalized_safe: Dict[str, Any] = {}
    if _HAS_NORMALIZER and "normalized" not in dir():
        pass
    elif _HAS_NORMALIZER:
        normalized_safe = normalized  # type: ignore[assignment]

    summary_rows = [
        ["req_form_cls",
         f"{GREEN if req_form_val == 'earliest' else RED}{req_form_val}{RESET}",
         f"{'✓ activa earliest' if req_form_val == 'earliest' else '✗ NO activa earliest'}"],
        ["indicator_ent",   _val(normalized_safe.get("indicator") or entities_raw.get("indicator")), ""],
        ["frequency_ent",   _val(normalized_safe.get("frequency") or entities_raw.get("frequency")), ""],
        ["period_ent",      _val(normalized_safe.get("period") or entities_raw.get("period")),      ""],
        ["price_ent",       _val(normalized_safe.get("price") or entities_raw.get("price")),        ""],
        ["seasonality_ent", _val(normalized_safe.get("seasonality") or entities_raw.get("seasonality")), ""],
        ["calc_mode_cls",   _val(calc_mode_val), ""],
    ]
    print_table(["Campo ResolvedEntities", "Valor", "Nota"], summary_rows)
    print()


if __name__ == "__main__":
    if len(sys.argv) > 1:
        # Modo single-shot: consulta pasada como argumento
        run(" ".join(sys.argv[1:]))
    else:
        # Modo interactivo: loop hasta Ctrl-C o línea vacía
        print(f"\n{BOLD}PIBot Classifier Diagnostic{RESET} — modo interactivo")
        print(f"  Endpoint : {PREDICT_URL}")
        print(f"  {DIM}Salir con Ctrl-C o dejando la consulta vacía.{RESET}\n")
        while True:
            try:
                query_input = input(f"{BOLD}>{RESET} ").strip()
            except (KeyboardInterrupt, EOFError):
                print("\nSaliendo.")
                break
            if not query_input:
                print("Saliendo.")
                break
            run(query_input)
            print()
