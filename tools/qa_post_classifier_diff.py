"""
qa_post_classifier_diff.py — Análisis clasificador (normalizado) vs post_classifier.

OBJETIVO
    Para cada consulta de la pauta QA (docs/PAUTA_QA_PB.xlsx), materializar en
    columnas:
      (I)  CLASIFICADOR (normalizado)          — lo que emite el clasificador+normalizer
      (J)  POST-CLASSIFIER (tras reglas)        — el estado luego de apply_business_rules
      (K)  REGLAS APLICADAS                     — traza de reglas que dispararon
      (L)  CAMBIO REQUERIDO EN EL CLASIFICADOR  — qué debería emitir el clasificador
                                                  DIRECTAMENTE para que, eliminando
                                                  el post_classifier, la salida sea
                                                  idéntica y consistente.

MODO LIVE (por defecto) — VALORES EXACTOS
    Consulta el endpoint /predict (PREDICT_URL, default http://localhost:8000/predict)
    a través del MISMO código de producción:
      1. orchestrator.classifier.classifier_agent._classify_with_jointbert(q)
         → ClassificationResult (heads + entidades normalizadas por el normalizer real).
      2. orchestrator.graph.nodes.data._extract_entities_from_state(state)
         → ResolvedEntities pre-reglas (idéntico a como lo arma el data_node).
      3. rules.post_classifier.apply_business_rules(ent) → estado post-reglas.
    Así los valores del clasificador son EXACTOS (no reconstruidos).

MODO OFFLINE (--offline) — FALLBACK
    Si el endpoint no está disponible, parsea la columna E existente y reconstruye
    frequency/seasonality/investment desde el texto (aproximado; ver hoja LEYENDA).

RUTEO
    Sólo la ruta 'value' (datos de serie) pasa por apply_business_rules.
    methodology/calendar → RAG; out_of_scope → scope_block (sin reglas de serie).
    El ruteo se deriva de cls.intent + Rule06 (calendario) + Rule05 (fuera de alcance),
    espejando orchestrator.graph.nodes.ingest.

USO
    python tools/qa_post_classifier_diff.py            # LIVE (default), escribe in-place
    python tools/qa_post_classifier_diff.py --dry-run  # LIVE, sólo imprime
    python tools/qa_post_classifier_diff.py --offline   # reconstrucción desde columna E
"""
from __future__ import annotations

import collections
import os
import re
import sys
from typing import Any, Dict, List, Optional, Tuple

import openpyxl
from openpyxl.styles import Alignment, Font, PatternFill

# El clasificador corre en uvicorn en el host. El default de config ("localhost")
# puede no resolver; forzamos 127.0.0.1 salvo que el shell exporte PREDICT_URL.
os.environ.setdefault("PREDICT_URL", "http://127.0.0.1:8000/predict")
os.environ.setdefault("PREDICT_TIMEOUT_SECONDS", "30")  # tolera cold-start del modelo

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

from rules.post_classifier import (  # noqa: E402
    ResolvedEntities,
    apply_business_rules,
    Rule05_FueraDeAlcance,
    Rule06_Calendario,
)

XLSX = os.path.join(_ROOT, "docs", "PAUTA_QA_PB.xlsx")
_RAG_ROUTES = {"methodology", "calendar", "out_of_scope"}

# Layout ancho: una columna por label del clasificador, replicado pre/post.
# (etiqueta de columna → atributo del ResolvedEntities)
_MATRIX_FIELDS: List[Tuple[str, str]] = [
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

# Campos del layout que el clasificador PUEDE emitir (para la columna de cambio).
# Excluye price (derivado; se expresa vía price_ent), hist y date_direction.
_MATRIX_ACTIONABLE = {
    "indicator", "calc_mode", "req_form", "frequency", "seasonality",
    "activity", "region", "region_cls", "investment", "investment_cls", "period",
}


def _norm(v: Any) -> str:
    if v is None or v == "" or v == []:
        return "∅"
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(str(x) for x in v) + "]"
    return str(v)


def matrix_snapshot(ent: ResolvedEntities) -> Dict[str, str]:
    return {label: _norm(getattr(ent, attr)) for label, attr in _MATRIX_FIELDS}


# ══════════════════════════════════════════════════════════════════════════════
# MODO LIVE — valores exactos desde /predict
# ══════════════════════════════════════════════════════════════════════════════

def _live_backend():
    from orchestrator.classifier.classifier_agent import _classify_with_jointbert
    from orchestrator.graph.nodes.data import _extract_entities_from_state
    return _classify_with_jointbert, _extract_entities_from_state


def classify_routing(question: str, cls: Any) -> str:
    """Espejo simplificado del ruteo de ingest.py."""
    intent = str(getattr(cls, "intent", "") or "").strip().lower()
    if Rule06_Calendario.is_calendar_intent(question):
        return "calendar"
    if intent in ("methodology", "method"):
        return "methodology"
    normalized = getattr(cls, "normalized", None) or {}
    context = str(getattr(cls, "context", "") or "").strip().lower() or "standalone"
    if Rule05_FueraDeAlcance.is_out_of_scope(question, normalized, None, context):
        return "out_of_scope"
    return "value"


def live_entities(question: str, retries: int = 2) -> Tuple[ResolvedEntities, str]:
    classify, extract = _live_backend()
    last_exc: Optional[Exception] = None
    for _ in range(retries + 1):
        try:
            cls = classify(question)
            break
        except Exception as exc:  # cold-start / timeout transitorio
            last_exc = exc
    else:
        raise last_exc  # type: ignore[misc]
    state = {"question": question, "classification": cls, "entities": []}
    _q, _e, ent = extract(state)
    routing = classify_routing(question, cls)
    return ent, routing


# ══════════════════════════════════════════════════════════════════════════════
# MODO OFFLINE — reconstrucción desde columna E (fallback)
# ══════════════════════════════════════════════════════════════════════════════

_SA_RE = re.compile(
    r"desestacionaliz\w*|sin\s+estacionalidad|ajustad[oa]\s+por\s+estacionalidad|"
    r"ajuste\s+estacional|serie\s+ajustada", re.IGNORECASE)
_FREQ_Q_RE = re.compile(r"\btrimestr\w*\b", re.IGNORECASE)
_FREQ_M_RE = re.compile(r"\bmes(?:es|ual)?\b|\bmensual(?:es)?\b", re.IGNORECASE)
_FREQ_A_RE = re.compile(r"\ba[nñ]os?\b|\banual(?:es)?\b|\bd[eé]cada\b", re.IGNORECASE)
_MONTH_RE = re.compile(
    r"\b(enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|"
    r"setiembre|octubre|noviembre|diciembre)\b", re.IGNORECASE)
_INVESTMENT_TERMS = {
    "consumo": "consumo", "demanda interna": "demanda_interna",
    "exportacion": "exportaciones", "exportación": "exportaciones",
    "importacion": "importaciones", "inversion": "fbcf",
    "inversión": "fbcf", "formacion bruta": "fbcf",
}
_FREQ_DEFAULT_BY_INDICATOR = {
    "imacec": "m", "pib": "q", "pib_per_capita": "a",
    "ahorro_externo": "q", "ahorro_externo_pib": "q",
}


def parse_classifier_cell(cell: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for part in str(cell or "").split("|"):
        if "=" in part:
            k, _, v = part.partition("=")
            out[k.strip()] = v.strip()
    return out


def _clean(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    v = v.strip()
    return None if v in ("", "-", "none", "None", "N/A") else v


def offline_entities(parsed: Dict[str, str], question: str) -> Tuple[ResolvedEntities, str]:
    q = question or ""
    indicator = _clean(parsed.get("indicator"))
    calc_mode = _clean(parsed.get("calc_mode"))
    req_form = _clean(parsed.get("req_form"))
    price_ent = _clean(parsed.get("price_ent"))
    routing = _clean(parsed.get("routing")) or "value"
    if routing == "out":
        routing = "out_of_scope"

    region_raw = _clean(parsed.get("region"))
    if region_raw in (None, "none"):
        region_cls, region_ent = None, None
    elif region_raw in ("general", "specific"):
        region_cls, region_ent = region_raw, None
    else:
        region_cls, region_ent = "specific", region_raw

    activity_raw = _clean(parsed.get("activity"))
    activity_cls, activity_ent = ("specific", activity_raw) if activity_raw else (None, None)

    if _SA_RE.search(q):
        seasonality = "sa"
    elif (calc_mode or "").lower() == "prev_period":
        seasonality = "sa"
    else:
        seasonality = "nsa"

    if _FREQ_Q_RE.search(q):
        frequency = "q"
    elif _FREQ_M_RE.search(q) or _MONTH_RE.search(q):
        frequency = "m"
    elif _FREQ_A_RE.search(q):
        frequency = "a"
    else:
        frequency = _FREQ_DEFAULT_BY_INDICATOR.get((indicator or "").lower())

    investment_cls = investment_ent = None
    ql = q.lower()
    for term, canon in _INVESTMENT_TERMS.items():
        if term in ql:
            investment_cls, investment_ent = "specific", canon
            break

    period_ent: List[Any] = list(re.findall(r"(?:19|20)\d{2}", q))

    ent = ResolvedEntities(
        indicator_ent=indicator, frequency_ent=frequency, seasonality_ent=seasonality,
        price_ent=price_ent, calc_mode_cls=calc_mode, req_form_cls=req_form,
        activity_ent=activity_ent, activity_cls=activity_cls, activity_cls_resolved=activity_cls,
        region_cls=region_cls, region_ent=region_ent,
        investment_cls=investment_cls, investment_ent=investment_ent,
        period_ent=period_ent, question=q,
    )
    return ent, routing


# ══════════════════════════════════════════════════════════════════════════════
# MAIN
# ══════════════════════════════════════════════════════════════════════════════

def main(dry_run: bool = False, offline: bool = False) -> None:
    wb = openpyxl.load_workbook(XLSX)
    ws = wb["GENERAL"]
    mode = "OFFLINE (reconstruido)" if offline else "LIVE (/predict — exacto)"

    # Limpia columnas de análisis previas (I..N) de GENERAL: el detalle por label
    # ahora vive en la hoja MATRIZ_LABELS.
    if ws.max_column >= 9:
        ws.delete_cols(9, ws.max_column - 8)

    n_changes = 0
    n_total = 0
    n_rag = 0
    field_counts: "collections.Counter[str]" = collections.Counter()
    rule_counts: "collections.Counter[str]" = collections.Counter()
    matrix_rows: List[Dict[str, Any]] = []

    for row in range(2, ws.max_row + 1):
        question = ws.cell(row=row, column=2).value
        if not question:
            continue
        question = str(question).strip()
        tipo = ws.cell(row=row, column=3).value or ""
        n_total += 1

        if offline:
            parsed = parse_classifier_cell(ws.cell(row=row, column=5).value)
            ent, routing = offline_entities(parsed, question)
        else:
            try:
                ent, routing = live_entities(question)
            except Exception as exc:  # pragma: no cover
                matrix_rows.append({"q": question, "tipo": tipo, "routing": "ERROR",
                                    "before": {}, "after": None, "reqs": [str(exc)], "rules": ""})
                print(f"[row {row}] ERROR: {exc}")
                continue

        before = matrix_snapshot(ent)
        price_ent_cls = _norm(ent.price_ent)

        if routing in _RAG_ROUTES:
            n_rag += 1
            matrix_rows.append({"q": question, "tipo": tipo, "routing": routing,
                                "before": before, "after": None, "reqs": [], "rules": ""})
            continue

        apply_business_rules(ent)
        after = matrix_snapshot(ent)
        # Cambio requerido: sólo campos que el clasificador puede emitir.
        reqs: List[str] = []
        for label in (lbl for lbl, _ in _MATRIX_FIELDS):
            if label in _MATRIX_ACTIONABLE and before[label] != after[label]:
                reqs.append(f"{label}: {before[label]} → {after[label]}")
        # price: el clasificador emite price_ent; el resolved price lo pone la regla.
        resolved_price = after["price"]
        if resolved_price != "∅" and price_ent_cls != resolved_price:
            reqs.append(f"price_ent: {price_ent_cls} → {resolved_price}")

        rules_trace = "; ".join(f"{r['category']}·{r['name']}" for r in ent.applied_rules) or "(ninguna)"
        for r in ent.applied_rules:
            rule_counts[r["name"]] += 1
        for line in reqs:
            m = re.match(r"([a-z_]+):", line)
            if m:
                field_counts[m.group(1)] += 1
        if reqs:
            n_changes += 1

        matrix_rows.append({"q": question, "tipo": tipo, "routing": routing,
                            "before": before, "after": after, "reqs": reqs, "rules": rules_trace})

    _write_matrix(wb, mode, matrix_rows)
    _write_summary(wb, mode, n_total, n_changes, n_rag, field_counts, rule_counts)
    _write_legend(wb, offline)
    print(f"Modo: {mode}")
    print(f"Filas con cambios requeridos en el clasificador: {n_changes}")
    if dry_run:
        print("[dry-run] no se escribió el archivo.")
        return
    wb.save(XLSX)
    print(f"Escrito: {XLSX}")


def _write_matrix(wb, mode: str, matrix_rows: List[Dict[str, Any]]) -> None:
    """Hoja ancha: una columna por label del clasificador, replicada pre/post,
    más la columna de cambio requerido SOLO a nivel de clasificador."""
    from openpyxl.utils import get_column_letter
    wrap = Alignment(wrap_text=True, vertical="top")
    center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    h_font = Font(bold=True, color="FFFFFF", size=9)
    cls_fill = PatternFill("solid", fgColor="305496")   # azul
    post_fill = PatternFill("solid", fgColor="548235")  # verde
    meta_fill = PatternFill("solid", fgColor="7F7F7F")  # gris
    change_hl = PatternFill("solid", fgColor="FFF2CC")  # amarillo suave (celda que cambió)
    req_fill = PatternFill("solid", fgColor="FCE4D6")   # naranja suave (col cambio)

    if "MATRIZ_LABELS" in wb.sheetnames:
        del wb["MATRIZ_LABELS"]
    # Insertar después de GENERAL.
    idx = wb.sheetnames.index("GENERAL") + 1 if "GENERAL" in wb.sheetnames else None
    s = wb.create_sheet("MATRIZ_LABELS", idx)

    n = len(_MATRIX_FIELDS)
    # Bloques de columnas (1-indexed)
    c_q, c_tipo, c_rout = 1, 2, 3
    cls_start = 4
    post_start = cls_start + n
    c_rules = post_start + n
    c_change = c_rules + 1

    # ── Fila 1: encabezados de grupo (merge) ──────────────────────────────────
    def group(col_start, col_end, text, fill):
        s.merge_cells(start_row=1, start_column=col_start, end_row=1, end_column=col_end)
        c = s.cell(row=1, column=col_start, value=text)
        c.font = Font(bold=True, color="FFFFFF"); c.fill = fill; c.alignment = center

    group(c_q, c_rout, "CONSULTA", meta_fill)
    group(cls_start, cls_start + n - 1, "CLASIFICADOR (normalizado) · " + mode, cls_fill)
    group(post_start, post_start + n - 1, "POST-CLASSIFIER (tras reglas)", post_fill)
    group(c_rules, c_rules, "Reglas", meta_fill)
    group(c_change, c_change, "CAMBIO REQUERIDO (solo clasificador)", req_fill)

    # ── Fila 2: nombres de columna ────────────────────────────────────────────
    def head(col, text, fill):
        c = s.cell(row=2, column=col, value=text)
        c.font = h_font; c.fill = fill; c.alignment = center
    head(c_q, "Q", meta_fill); head(c_tipo, "Tipo", meta_fill); head(c_rout, "routing", meta_fill)
    for i, (label, _) in enumerate(_MATRIX_FIELDS):
        head(cls_start + i, label, cls_fill)
        head(post_start + i, label, post_fill)
    head(c_rules, "aplicadas", meta_fill)
    head(c_change, "sin post_classifier.py", req_fill)

    # ── Datos ─────────────────────────────────────────────────────────────────
    r = 3
    for mr in matrix_rows:
        s.cell(row=r, column=c_q, value=mr["q"]).alignment = wrap
        s.cell(row=r, column=c_tipo, value=mr["tipo"]).alignment = wrap
        s.cell(row=r, column=c_rout, value=mr["routing"]).alignment = wrap
        before, after = mr["before"], mr["after"]
        for i, (label, _) in enumerate(_MATRIX_FIELDS):
            bval = before.get(label, "")
            s.cell(row=r, column=cls_start + i, value=bval).alignment = center
            if after is None:
                # ruta RAG/scope: no hay post
                pc = s.cell(row=r, column=post_start + i, value="—")
                pc.alignment = center
            else:
                aval = after.get(label, "")
                pc = s.cell(row=r, column=post_start + i, value=aval)
                pc.alignment = center
                if aval != bval:
                    pc.fill = change_hl  # resalta lo que cambió la regla
        if after is None:
            s.cell(row=r, column=c_rules, value="(ruteo RAG/scope)").alignment = wrap
            cc = s.cell(row=r, column=c_change, value="N/A — no depende de reglas de serie")
        else:
            s.cell(row=r, column=c_rules, value=mr["rules"]).alignment = wrap
            cc = s.cell(row=r, column=c_change,
                        value="\n".join(mr["reqs"]) if mr["reqs"]
                        else "sin cambios (clasificador ya consistente)")
            if mr["reqs"]:
                cc.fill = req_fill
        cc.alignment = wrap
        r += 1

    # Anchos y freeze
    s.column_dimensions[get_column_letter(c_q)].width = 40
    s.column_dimensions[get_column_letter(c_tipo)].width = 18
    s.column_dimensions[get_column_letter(c_rout)].width = 12
    for i in range(n):
        s.column_dimensions[get_column_letter(cls_start + i)].width = 11
        s.column_dimensions[get_column_letter(post_start + i)].width = 11
    s.column_dimensions[get_column_letter(c_rules)].width = 34
    s.column_dimensions[get_column_letter(c_change)].width = 40
    s.freeze_panes = s.cell(row=3, column=cls_start)


# Mapa campo → (regla que lo produce, propuesta para el clasificador)
_FIELD_PROPOSAL: Dict[str, Tuple[str, str]] = {
    "price_ent": ("Rule09 assign_price",
                  "Añadir un head/entidad de PRECIO al clasificador (enc por defecto; "
                  "co en nominal/nivel/precios corrientes). Hoy el clasificador nunca lo emite."),
    "calc_mode": ("Rule14/17/18 (PIB actividad y regional), Rule10 (share)",
                  "Emitir calc_mode=yoy por defecto para PIB por actividad y PIB regional; "
                  "share cuando hay intención de participación."),
    "activity": ("Rule07 imacec_default_activity",
                 "Cuando indicator=imacec sin actividad, emitir activity=imacec (serie agregada)."),
    "frequency": ("Rule03/04/13/16",
                  "Fijar frecuencia canónica: IMACEC→m, PIB no-mensual→q, PIB largo plazo/anual→a, "
                  "earliest según estacionalidad."),
    "period": ("Rule13/16",
               "Aplicar pisos históricos (PIB 1960 / IMACEC 1996) y limpiar períodos plurianuales "
               "mal resueltos a un solo trimestre."),
    "indicator": ("Rule15 crecimiento_anios_to_pib",
                  "'crecimiento' + horizonte en años → indicator=pib (no imacec por defecto)."),
    "investment_cls": ("Rule10 detect_share_intent", "Detectar intención de participación."),
    "req_form": ("Rule04", "Consistencia req_form al redirigir PIB mensual→trimestral."),
    "seasonality": ("Rule02", "sa en variaciones naturales / desestacionalizado."),
    "region_cls": ("Rule17 pib_regional_ranking",
                   "region_cls=general en rankings 'qué región creció más/menos'."),
    "region": ("Rule12", "Clarificación de alias geográficos."),
}


def _write_summary(wb, mode, n_total, n_changes, n_rag, field_counts, rule_counts) -> None:
    from openpyxl.utils import get_column_letter
    wrap = Alignment(wrap_text=True, vertical="top")
    title_font = Font(bold=True, size=14)
    h_font = Font(bold=True, color="FFFFFF")
    h_fill = PatternFill("solid", fgColor="305496")
    sub_font = Font(bold=True, size=11)

    if "RESUMEN" in wb.sheetnames:
        del wb["RESUMEN"]
    s = wb.create_sheet("RESUMEN", 0)  # primera hoja
    r = 1

    def put(row, col, val, font=None, fill=None):
        c = s.cell(row=row, column=col, value=val)
        c.alignment = wrap
        if font:
            c.font = font
        if fill:
            c.fill = fill
        return c

    put(r, 1, "PIBot · Análisis clasificador vs post_classifier", title_font); r += 1
    put(r, 1, f"Fuente: {mode}", Font(italic=True, size=9)); r += 2

    put(r, 1, "Consultas analizadas", sub_font); put(r, 2, n_total); r += 1
    put(r, 1, "Ruta datos (value) con cambios requeridos", sub_font); put(r, 2, n_changes); r += 1
    put(r, 1, "Ruta RAG/scope (sin reglas de serie)", sub_font); put(r, 2, n_rag); r += 2

    # Tabla 1: campos que el clasificador debería emitir + propuesta
    put(r, 1, "QUÉ DEBERÍA EMITIR EL CLASIFICADOR (para eliminar el post_classifier)", sub_font); r += 1
    for ci, htxt in enumerate(["Campo", "Nº consultas", "Regla que lo suple hoy", "Propuesta para el clasificador"], start=1):
        put(r, ci, htxt, h_font, h_fill)
    r += 1
    for field, cnt in field_counts.most_common():
        rule, prop = _FIELD_PROPOSAL.get(field, ("—", "—"))
        put(r, 1, field); put(r, 2, cnt); put(r, 3, rule); put(r, 4, prop)
        r += 1
    r += 1

    # Tabla 2: reglas del post_classifier más disparadas
    put(r, 1, "REGLAS DEL POST_CLASSIFIER MÁS DISPARADAS", sub_font); r += 1
    for ci, htxt in enumerate(["Regla (name)", "Nº consultas"], start=1):
        put(r, ci, htxt, h_font, h_fill)
    r += 1
    for name, cnt in rule_counts.most_common():
        put(r, 1, name); put(r, 2, cnt)
        r += 1
    r += 1

    # Recomendación
    put(r, 1, "RECOMENDACIÓN", sub_font); r += 1
    reco = (
        "El ~90% del trabajo del post_classifier es asignar price_ent (Rule09) y forzar "
        "calc_mode=yoy en PIB por actividad/regional (Rule14/17/18). Si el clasificador incorpora "
        "(1) un head de PRECIO y (2) calc_mode=yoy por defecto para esos casos, se elimina la mayoría "
        "de las reglas. El resto son defaults deterministas de bajo volumen (frecuencia IMACEC/earliest, "
        "activity=imacec, pisos históricos) igualmente trasladables al clasificador. "
        "Detalle por consulta y por label en la hoja MATRIZ_LABELS."
    )
    put(r, 1, reco)
    s.merge_cells(start_row=r, start_column=1, end_row=r, end_column=4)
    s.row_dimensions[r].height = 90

    for col, w in ((1, 26), (2, 14), (3, 34), (4, 70)):
        s.column_dimensions[get_column_letter(col)].width = w


def _write_legend(wb, offline: bool) -> None:
    wrap = Alignment(wrap_text=True, vertical="top")
    if "LEYENDA" in wb.sheetnames:
        del wb["LEYENDA"]
    leg = wb.create_sheet("LEYENDA")
    legend = [
        ("ANÁLISIS: Clasificador (normalizado) vs post_classifier", ""),
        ("", ""),
        ("Hoja RESUMEN", "Agregados y propuesta para el clasificador."),
        ("Hoja MATRIZ_LABELS", "Una columna por label. Bloque azul = clasificador (normalizado); "
                               "bloque verde = post-classifier (tras reglas)."),
        ("  fuente", "OFFLINE: columna E reconstruida." if offline
                     else "LIVE: /predict vía classifier_agent + data_node (valores EXACTOS)."),
        ("  celda amarilla", "Valor del bloque POST que cambió respecto al clasificador (lo tocó una regla)."),
        ("  col. CAMBIO REQUERIDO", "Qué debería emitir el clasificador DIRECTAMENTE para que, "
                                    "sin post_classifier.py, la salida sea idéntica."),
        ("Símbolo ∅", "Valor vacío / no seteado."),
        ("Excluidos del cambio", "hist, date_direction y price (resolved) son flags derivados aguas "
                                 "abajo, no heads del clasificador. price se expresa como price_ent→resuelto."),
        ("Ruteo", "Sólo routing=value pasa por el data node y por apply_business_rules. "
                  "methodology/calendar → RAG; out_of_scope → scope_block (sin reglas de serie). "
                  "En esas filas el bloque POST va con '—'."),
        ("Hoja GENERAL", "Pauta QA original (columnas B–H), intacta."),
    ]
    if offline:
        legend += [
            ("", ""),
            ("Campos reconstruidos", "seasonality/frequency/investment NO estaban en columna E; "
                                     "se derivan del texto (aproximado, puede diferir del vivo)."),
        ]
    for i, (a, b) in enumerate(legend, start=1):
        leg.cell(row=i, column=1, value=a).font = Font(bold=(b == "" and a != ""))
        leg.cell(row=i, column=2, value=b).alignment = wrap
    leg.column_dimensions["A"].width = 24
    leg.column_dimensions["B"].width = 92


if __name__ == "__main__":
    main(dry_run="--dry-run" in sys.argv, offline="--offline" in sys.argv)
