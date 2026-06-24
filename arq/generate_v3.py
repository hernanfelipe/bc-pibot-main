"""
Genera arq/analisis_tipos_consulta_v3.html — estado actual del código PIBot.
Ejecutar:  uv run python arq/generate_v3.py
"""
from pathlib import Path

# ── Estilos (mismo CSS que v2) ───────────────────────────────────────────────
CSS = """
    *, *::before, *::after { box-sizing: border-box; margin: 0; padding: 0; }
    body { font-family: "Segoe UI", Arial, sans-serif; font-size: 14px; background: #f4f6f9; color: #222; line-height: 1.55; }
    header { background: #003566; color: #fff; padding: 28px 40px 20px; }
    header h1 { font-size: 22px; font-weight: 700; letter-spacing: .4px; }
    header p  { font-size: 13px; color: #aad4ff; margin-top: 6px; }
    main { max-width: 1560px; margin: 30px auto; padding: 0 24px 60px; }

    .arch-box { background: #fff; border-left: 5px solid #003566; border-radius: 6px;
                padding: 18px 22px; margin-bottom: 32px; font-size: 13px; }
    .arch-box h2 { font-size: 15px; margin-bottom: 10px; color: #003566; }

    .card { background: #fff; border-radius: 8px; box-shadow: 0 2px 8px rgba(0,0,0,.08);
            margin-bottom: 32px; overflow: hidden; }
    .card-header { display: flex; align-items: center; gap: 14px;
                   padding: 14px 22px; color: #fff; }
    .card-header .badge { font-size: 11px; font-weight: 700; background: rgba(255,255,255,.22);
                          border-radius: 12px; padding: 2px 10px; white-space: nowrap; }
    .card-header h2 { font-size: 15px; font-weight: 700; }
    .card-body { padding: 16px 22px 20px; }

    .c0  { background: #5a67d8; } .c1  { background: #2b7a0b; } .c2  { background: #b45309; }
    .c3  { background: #0369a1; } .c4  { background: #7c3aed; } .c5  { background: #b91c1c; }
    .c6  { background: #1d4ed8; } .c7  { background: #065f46; } .c8  { background: #92400e; }
    .c9  { background: #0f766e; } .c10 { background: #6d28d9; } .c11 { background: #155e75; }
    .c12 { background: #1e40af; } .c13 { background: #374151; } .c14 { background: #047857; }

    table { width: 100%; border-collapse: collapse; font-size: 13px; margin-top: 12px; }
    th { background: #f1f5f9; text-align: left; padding: 8px 12px; font-weight: 600;
         border-bottom: 2px solid #e2e8f0; color: #334155; width: 190px; vertical-align: top; white-space: nowrap; }
    td { padding: 8px 12px; border-bottom: 1px solid #e8edf3; vertical-align: top; }
    tr:last-child td { border-bottom: none; }
    tr:hover td { background: #f8fafc; }
    tr.sep-rule td, tr.sep-rule th { background: #f8fafc; border-top: 2px solid #cbd5e1; }

    .pseudo-wrap { background: #0f172a; border-radius: 6px; padding: 2px 0 4px; margin-top: 8px; }
    .pseudo-label { font-size: 10px; color: #64748b; padding: 4px 12px 2px; font-family: monospace; text-transform: uppercase; letter-spacing:.5px; }
    .pseudo-code { font-family: "Cascadia Code","Consolas","Courier New",monospace;
                   font-size: 12px; background: #0f172a; color: #e2e8f0;
                   border-radius: 4px; padding: 8px 12px; overflow-x: auto;
                   white-space: pre; line-height: 1.65; margin: 0; }
    .pseudo-code .kw  { color: #f472b6; font-weight: bold; }
    .pseudo-code .cond { color: #93c5fd; }
    .pseudo-code .act  { color: #4ade80; }
    .pseudo-code .reg  { color: #fbbf24; font-style: italic; }
    .pseudo-code .bug  { color: #f87171; font-weight: bold; }
    .pseudo-code .cm   { color: #475569; }

    .llm-wrap { background: #1e1b4b; border-radius: 6px; padding: 2px 0 4px; margin-top: 8px; }
    .llm-label { font-size: 10px; color: #818cf8; padding: 4px 12px 2px; font-family: monospace; text-transform: uppercase; letter-spacing:.5px; }
    .llm-code  { font-family: "Cascadia Code","Consolas","Courier New",monospace;
                 font-size: 12px; background: #1e1b4b; color: #e0e7ff;
                 border-radius: 4px; padding: 8px 12px; overflow-x: auto;
                 white-space: pre; line-height: 1.65; margin: 0; }
    .llm-code .fn   { color: #a5b4fc; font-weight: bold; }
    .llm-code .cond { color: #c4b5fd; }
    .llm-code .inj  { color: #6ee7b7; }
    .llm-code .cm   { color: #4c4b7a; }

    details.instr-expand { margin-top: 6px; }
    details.instr-expand > summary { font-size: 10.5px; color: #818cf8; cursor: pointer;
      font-family: monospace; letter-spacing:.5px; text-transform: uppercase;
      user-select: none; outline: none; padding: 3px 0; list-style: none; }
    details.instr-expand > summary::before { content: "▶ ver texto literal enviado al LLM"; }
    details.instr-expand[open] > summary::before { content: "▼ ocultar texto literal"; }
    .instr-literal { background: #1c1a3e; border-left: 3px solid #6366f1;
      border-radius: 0 4px 4px 0; padding: 10px 14px; margin-top: 4px;
      font-size: 11.5px; color: #c7d2fe; white-space: pre-wrap; line-height: 1.65;
      font-family: "Segoe UI", Arial, sans-serif; }
    .instr-literal .R { color: #fde68a; font-weight: bold; }
    .instr-literal .P { color: #fca5a5; font-weight: 600; }
    .instr-literal .O { color: #6ee7b7; font-weight: 600; }

    .json-outer { background: #1e293b; border-radius: 6px; padding: 2px 0 4px; margin-top: 6px; }
    .json-label { font-size: 10px; color: #94a3b8; padding: 4px 12px 2px; font-family: monospace; text-transform: uppercase; letter-spacing:.5px; }
    .json-block { font-family: "Cascadia Code","Consolas","Courier New",monospace;
                  font-size: 11.5px; background: #1e293b; color: #e2e8f0;
                  border-radius: 4px; padding: 8px 12px; overflow-x: auto;
                  white-space: pre; line-height: 1.5; margin: 0; }
    .json-block .k    { color: #7dd3fc; }
    .json-block .s    { color: #86efac; }
    .json-block .n    { color: #fbbf24; }
    .json-block .warn { color: #f87171; font-weight: bold; }
    .json-block .ok   { color: #4ade80; font-weight: bold; }

    .pill { display: inline-block; border-radius: 10px; padding: 2px 9px;
            font-size: 11.5px; font-weight: 600; white-space: nowrap; }
    .pill-green  { background: #dcfce7; color: #166534; }
    .pill-red    { background: #fee2e2; color: #991b1b; }
    .pill-yellow { background: #fef9c3; color: #854d0e; }
    .pill-blue   { background: #dbeafe; color: #1e40af; }
    .pill-gray   { background: #f1f5f9; color: #475569; }
    .pill-purple { background: #ede9fe; color: #5b21b6; }

    .pu-list { margin: 0; padding-left: 18px; }
    .pu-list li { margin-bottom: 3px; color: #374151; font-style: italic; }
    .pu-list li.log { font-weight: 600; color: #1e40af; font-style: normal; }
    .pu-list li.log::after { content: " ← log"; font-size: 10px; color: #60a5fa; font-weight: normal; }

    code { background: #f0f4fa; border-radius: 3px; padding: 1px 5px;
           font-family: "Cascadia Code","Consolas",monospace; font-size: 12px; }

    .bug-box    { background: #fff1f2; border-left: 4px solid #dc2626;
                  border-radius: 4px; padding: 8px 12px; margin-top: 8px;
                  font-size: 12.5px; color: #7f1d1d; }
    .mejora-box { background: #f0fdf4; border-left: 4px solid #16a34a;
                  border-radius: 4px; padding: 8px 12px; margin-top: 8px;
                  font-size: 12.5px; color: #14532d; }
    .obs-box    { background: #eff6ff; border-left: 4px solid #3b82f6;
                  border-radius: 4px; padding: 8px 12px; margin-top: 8px;
                  font-size: 12.5px; color: #1e3a5f; }

    .summary-section { margin-top: 40px; }
    .summary-section h2 { font-size: 17px; margin-bottom: 16px; color: #003566;
                          border-bottom: 2px solid #003566; padding-bottom: 6px; }
    .sum-table th { width: auto; white-space: normal; }

    /* ── MINUTA ── */
    .minuta-section { background:#fff; border-radius:8px; box-shadow:0 2px 8px rgba(0,0,0,.1);
                      margin-bottom:32px; overflow:hidden; }
    .minuta-header  { background:#1e3a5f; color:#fff; padding:16px 24px; }
    .minuta-header h2 { font-size:17px; font-weight:700; }
    .minuta-header p  { font-size:12px; color:#93c5fd; margin-top:4px; }
    .minuta-body    { padding:20px 24px; }
    .minuta-body h3 { font-size:13px; font-weight:700; color:#1e3a5f; margin:18px 0 8px;
                      padding-bottom:4px; border-bottom:2px solid #e2e8f0; text-transform:uppercase; letter-spacing:.4px; }
    .minuta-body h3:first-child { margin-top:0; }
    .bug-card { background:#fef2f2; border:1px solid #fecaca; border-radius:6px;
                padding:12px 16px; margin-bottom:10px; }
    .bug-card .bc-q  { font-weight:700; color:#991b1b; font-size:13px; margin-bottom:4px; }
    .bug-card .bc-r  { font-size:12px; color:#374151; background:#fff3f3;
                       border-left:3px solid #f87171; padding:6px 10px; border-radius:3px;
                       margin:6px 0; white-space:pre-wrap; font-family:monospace; line-height:1.55; }
    .bug-card .bc-p  { font-size:12px; color:#b91c1c; font-weight:600; margin-top:4px; }
    .obs-card { background:#fffbeb; border:1px solid #fde68a; border-radius:6px;
                padding:12px 16px; margin-bottom:10px; }
    .obs-card .bc-q  { font-weight:700; color:#78350f; font-size:13px; margin-bottom:4px; }
    .obs-card .bc-r  { font-size:12px; color:#374151; background:#fffde7;
                       border-left:3px solid #f59e0b; padding:6px 10px; border-radius:3px;
                       margin:6px 0; white-space:pre-wrap; font-family:monospace; line-height:1.55; }
    .obs-card .bc-p  { font-size:12px; color:#92400e; font-weight:600; margin-top:4px; }
    .mtable { width:100%; border-collapse:collapse; font-size:12.5px; margin-top:8px; }
    .mtable th { background:#1e3a5f; color:#fff; padding:8px 12px; text-align:left;
                 font-weight:600; border:1px solid #1e3a5f; }
    .mtable td { padding:7px 11px; border:1px solid #e2e8f0; vertical-align:top; }
    .mtable tr:nth-child(even) td { background:#f8fafc; }
    .mtable td.tipo-num { text-align:center; font-weight:700; color:#1e3a5f;
                          width:44px; white-space:nowrap; }
    .mtable code.corr { background:#fef2f2; color:#b91c1c; padding:1px 5px;
                        border-radius:3px; font-size:11px; }
    .otros-list { list-style:none; padding:0; margin:0; }
    .otros-list li { font-size:12.5px; padding:7px 0; border-bottom:1px solid #f1f5f9; }
    .otros-list li:last-child { border-bottom:none; }
    .otros-list li::before { content:"▸ "; color:#6366f1; font-weight:700; }
    .pu-mtable { width:100%; border-collapse:collapse; font-size:12px; margin-top:8px; }
    .pu-mtable th { background:#334155; color:#fff; padding:7px 11px; text-align:left; font-weight:600; border:1px solid #334155; }
    .pu-mtable td { padding:6px 11px; border:1px solid #e2e8f0; vertical-align:top; }
    .pu-mtable tr:nth-child(even) td { background:#f8fafc; }
    .pu-mtable td.pnum { text-align:center; font-weight:700; color:#334155; width:40px; }
    .pu-mtable ul { margin:0; padding-left:16px; }
    .pu-mtable ul li { padding:1px 0; }
    .pu-mtable ul li.min { font-weight:700; color:#1d4ed8; }
    .pu-mtable ul li.corr { color:#b91c1c; }
    .pu-mtable ul li.corr::after { content:" ← A CORREGIR"; font-size:10px; font-weight:700; }

    @media (max-width: 900px) { th { width: 120px; } header { padding: 20px; } main { padding: 0 12px 40px; } }
"""

# ── helpers ──────────────────────────────────────────────────────────────────
def card(tipo, color_cls, title, rows_html):
    return f"""
<div class="card">
  <div class="card-header {color_cls}"><span class="badge">TIPO {tipo}</span><h2>{title}</h2></div>
  <div class="card-body">
    <table>
{rows_html}
    </table>
  </div>
</div>"""

def row(label, content, sep=False):
    cls = ' class="sep-rule"' if sep else ''
    return f'      <tr{cls}><th>{label}</th><td>{content}</td></tr>'

def pu(*items):
    li = "\n".join(
        f'        <li class="log">{i[4:]}</li>' if i.startswith("LOG:") else f'        <li>{i}</li>'
        for i in items
    )
    return f'<ul class="pu-list">\n{li}\n      </ul>'

def pseudo(label, code):
    return (f'<div class="pseudo-wrap"><div class="pseudo-label">{label}</div>'
            f'<pre class="pseudo-code">{code}</pre></div>')

def llm_block(label, code, literal=""):
    detail = ""
    if literal:
        detail = (f'<details class="instr-expand"><summary></summary>'
                  f'<div class="instr-literal">{literal}</div></details>')
    return (f'<div class="llm-wrap"><div class="llm-label">{label}</div>'
            f'<pre class="llm-code">{code}</pre>{detail}</div>')

def json_block(label, code):
    return (f'<div class="json-outer"><div class="json-label">{label}</div>'
            f'<pre class="json-block">{code}</pre></div>')

def pill(text, color):
    return f'<span class="pill pill-{color}">{text}</span>'

def bug(text):  return f'<div class="bug-box">🐛 {text}</div>'
def mejora(text): return f'<div class="mejora-box">💡 {text}</div>'
def obs(text):  return f'<div class="obs-box">ℹ️ {text}</div>'

# ── TIPO 0 — Consultas Metodológicas ─────────────────────────────────────────
T0 = card(0, "c0", "Consultas Metodológicas", "\n".join([
    row("R1 — PU Ejemplos", pu(
        "cómo se calcula el pib",
        "qué es el ajuste estacional",
        "cuáles son los componentes del pib del gasto",
    )),
    row("R2 — PREDICT_URL", "<code>intent = \"methodology\"</code> → normalizado a <code>\"method\"</code>"),
    row("R3 — INTENT_CLASSIFIER", "<code>macro=1, intent=method, context=standalone</code>; NER puede devolver <code>indicator=imacec</code> (sesgo default)"),
    row("R4 — Regla post_classifier", f'{pill("NO", "red")} — el ruteo ocurre en <code>ingest.py</code> antes de <code>apply_business_rules()</code>; <code>intent==\"method\"</code> fuerza ruta RAG directamente', sep=True),
    row("R5 — Instrucción LLM", f'{pill("N/A", "gray")} — va directo al nodo RAG; <code>response.py</code> no se invoca'),
    row("R6 — calc_mode final", pill("N/A", "gray")),
    row("R7 — freq. final", pill("N/A", "gray")),
    row("R8 — Clasificación real (log)", obs('"cual es el imacec de Junio" → <code>intent=method, conf=0.98</code> → rutea a RAG en lugar de DATA. Dato existe pero no se entrega. Caso borde de confusión metodología/datos.')),
    row("R9 — Mejoras", mejora('Entrenar head <code>intent="calendar"</code> para separar metodología de calendario. Agregar guardia en <code>ingest.py</code>: si <code>intent="method"</code> + NER tiene <code>indicator+period</code> → forzar ruta DATA.')),
    row("R10 — Eliminable", pill("N/A", "gray")),
]))

# ── TIPO 1 — Contribución Grupal ─────────────────────────────────────────────
T1_pseudo = pseudo("PSEUDO-CÓDIGO — Rule01_ContribucionGrupal.force_general",
    '<span class="kw">IF</span> <span class="cond">calc_mode_cls == "contribution"</span>\n'
    '<span class="kw">AND</span> <span class="cond">investment_cls == "specific"</span>\n'
    '<span class="kw">AND</span> <span class="cond">investment_cls in (None, "none")</span>  '
    '<span class="cm">← condición IMPOSIBLE (¡siempre False!)</span>\n'
    '<span class="kw">AND</span> <span class="cond">region_cls in (None, "none")</span>\n'
    '<span class="kw">THEN</span> <span class="act">ent.activity_cls_resolved = "general"</span>    '
    '<span class="bug">⚠ BUG: nunca se ejecuta</span>\n\n'
    '<span class="cm">────────────────────────────────────────</span>\n'
    '<span class="kw">IF</span> <span class="cond">calc_mode_cls == "contribution"</span>\n'
    '<span class="kw">AND</span> <span class="cond">investment_cls == "specific"</span>\n'
    '<span class="kw">AND</span> <span class="cond">investment_ent == "demanda_interna"</span>\n'
    '<span class="kw">THEN</span> <span class="act">ent.investment_cls = "general"</span>'
)
T1_llm = llm_block(
    "DISPARADOR EN response.py — build_messages()",
    '<span class="cm">// effective_calc_mode = "contribution" (clasificador o Rule01)</span>\n'
    '<span class="kw">if</span> <span class="cond">effective_calc_mode == "contribution"</span>\n'
    '    <span class="kw">and not</span> <span class="cond">is_specific_contribution_query</span>:\n'
    '  messages.append(<span class="fn">_build_metric_priority_instruction</span>(<span class="inj">"contribution"</span>))\n'
    '<span class="cm">// SIEMPRE inyectado:</span>\n'
    '<span class="kw">messages.append</span>(<span class="fn">_build_recommendation_length_instruction</span>())',
    '<span class="R">REGLA ESTRICTA DE REDACCION PARA CONTRIBUCIONES (MODO RANKING):</span>\n'
    '1. Apertura con periodo + variación agregada del indicador en %, verbo creció/disminuyó.\n'
    '2. Listado por actividad: CONTRIBUCIONES en PUNTOS PORCENTUALES con signo explícito. Unidad obligatoria: pp (NO %).\n'
    '3. Redondea a 1 decimal: 0,54 → "+0,5pp"; -0,67 → "-0,7pp".\n'
    '4. Ordena por VALOR ABSOLUTO (mayor primero). Separa positivas de negativas.\n'
    '<span class="P">PROHIBIDO usar \'%\' junto al valor de actividad.</span> <span class="P">PROHIBIDO verbos por actividad.</span>\n'
    'Plantilla obligatoria: \'[Actividad] **±X,Xpp**\'.\n'
    'Flujo: list_series → rank_series(metric=\'value\', order=\'desc\').\n\n'
    '<span class="R">REGLA DE RECOMENDACIÓN</span> (siempre inyectada): oración única, mínimo 16 palabras, conectada con la consulta.'
)
T1_log = json_block(
    'PU: "que actividad afecto al aumento del pib el primer trimestre del 2020"',
    '{\n'
    '  <span class="k">"intents"</span>:    { <span class="k">"calc_mode"</span>: <span class="ok">"contribution"</span>, <span class="k">"activity"</span>: <span class="ok">"general"</span> },\n'
    '  <span class="k">"entities_normalized"</span>: {\n'
    '    <span class="k">"indicator"</span>: <span class="ok">["pib"]</span>,  <span class="k">"frequency"</span>: <span class="ok">["q"]</span>,\n'
    '    <span class="k">"activity"</span>:  <span class="warn">[]</span>,    <span class="cm">// activity_cls=general → NER no extrae actividad específica</span>\n'
    '    <span class="k">"period"</span>:    <span class="ok">["2020-01-01","2020-03-31"]</span>\n'
    '  }\n'
    '}'
)
T1 = card(1, "c1", "Contribución Grupal", "\n".join([
    row("R1 — PU Ejemplos", pu(
        "LOG:que actividad afecto al aumento del pib el primer trimestre del 2020",
        "LOG:que actividad afecto al aumento del pib",
        "LOG:que actividad afecto al aumento del imacec",
        "cuánto contribuyó la demanda interna al pib",
    )),
    row("R2 — PREDICT_URL", "<code>calc_mode=\"contribution\"</code>, <code>activity_cls=\"general\"</code>"),
    row("R3 — INTENT_CLASSIFIER", "<code>activity=[\"general\", conf≈0.999]</code>, NER devuelve <code>activity=[]</code> (sin actividad específica)"),
    row("R4 — Regla post_classifier", f'{pill("SÍ", "blue")} <code>Rule01_ContribucionGrupal</code><br/>{T1_pseudo}', sep=True),
    row("R5 — Instrucción LLM", T1_llm),
    row("R6 — calc_mode final", pill("contribution", "blue")),
    row("R7 — freq. final", "Q (PIB) | M (IMACEC)"),
    row("R8 — Clasificación real (log)", T1_log),
    row("R9 — Mejoras",
        bug('Condición imposible en <code>_matches_force_general</code>: <code>investment_cls == "specific" AND investment_cls in (None,"none")</code> nunca puede ser True. Corregir a: <code>investment_cls in (None,"none","general")</code>') +
        mejora('Si el clasificador aprende <code>activity_cls="general"</code> consistentemente, la regla completa puede eliminarse.')
    ),
    row("R10 — Eliminable", pill("Parcialmente", "yellow") + " — corregir bug primero; luego entrenar modelo"),
]))

# ── TIPO 2 — Variaciones de Frecuencia / Desestacionalizado ──────────────────
T2_pseudo = pseudo("PSEUDO-CÓDIGO — Rule02.natural_freq_is_prev_period",
    '<span class="kw">IF</span> <span class="cond">NOT YOY_KEYWORDS_RE</span>.search(question)          <span class="cm">// sin "interanual","año anterior"…</span>\n'
    '<span class="kw">AND</span> <span class="cond">calc_mode_cls NOT IN</span> ("contribution","share","prev_period")\n'
    '<span class="kw">AND</span> (  (<span class="cond">indicator_ent == "imacec"</span> <span class="kw">AND</span> <span class="reg">VAR_MENSUAL_RE</span>.search(question))\n'
    '    <span class="kw">OR</span> (<span class="cond">indicator_ent == "pib"</span>   <span class="kw">AND</span> <span class="reg">VAR_TRIMESTRAL_RE</span>.search(question))  )\n'
    '<span class="kw">THEN</span>\n'
    '  <span class="act">ent.calc_mode_cls  = "prev_period"</span>\n'
    '  <span class="act">ent.seasonality_ent = "sa"</span>\n\n'
    '<span class="cm">────────────────────────────────────────</span>\n'
    '<span class="kw">REGLA 2b</span> — Rule02.sa_implies_prev_period\n'
    '<span class="kw">IF</span> <span class="cond">seasonality_ent == "sa"</span>\n'
    '<span class="kw">AND</span> <span class="cond">calc_mode_cls IN ("", "original")</span>\n'
    '<span class="kw">AND</span> <span class="cond">NOT YOY_KEYWORDS_RE</span>.search(question)\n'
    '<span class="kw">THEN</span> <span class="act">ent.calc_mode_cls = "prev_period"</span>'
)
T2_llm = llm_block(
    "DISPARADOR EN response.py — build_messages()",
    '<span class="kw">if</span> <span class="cond">effective_calc_mode == "prev_period"</span>:\n'
    '  messages.append(<span class="fn">_build_metric_priority_instruction</span>(<span class="inj">"prev_period"</span>))\n'
    '<span class="kw">messages.append</span>(<span class="fn">_build_recommendation_length_instruction</span>())',
    '<span class="R">REGLA ESTRICTA DE REDACCION (variación período anterior):</span>\n'
    '1. Reporta PRIMERO el valor de \'pct\' (variación respecto al período anterior).\n'
    '<span class="P">PROHIBIDO mencionar la variación interanual o anual.</span> NO uses \'respecto al año anterior\', \'variación interanual\', ni yoy_pct.\n'
    '<span class="P">PROHIBIDO mencionar el nivel del índice / valor absoluto.</span>\n'
    'Estructura recomendada: \'En &lt;período&gt;, el &lt;indicador&gt; desestacionalizado varió <b>X,X%</b> respecto al período anterior.\'\n\n'
    '<span class="R">REGLA DE RECOMENDACIÓN</span> (siempre inyectada): oración única, mínimo 16 palabras.'
)
T2_log1 = json_block(
    'PU: "cual es la variación trimestral del PIB"',
    '{\n'
    '  <span class="k">"routing"</span>: { <span class="k">"intent"</span>: <span class="s">"value"</span>, <span class="k">"confidence"</span>: <span class="n">0.9990</span> },\n'
    '  <span class="k">"intents"</span>: { <span class="k">"calc_mode"</span>: <span class="warn">"prev_period"</span>, <span class="cm">// ✓ clasificador lo produce directamente</span> },\n'
    '  <span class="k">"entities_normalized"</span>: { <span class="k">"indicator"</span>: <span class="ok">["pib"]</span>, <span class="k">"frequency"</span>: <span class="ok">["q"]</span>, <span class="k">"seasonality"</span>: <span class="ok">["sa"]</span> }\n'
    '}'
)
T2_log2 = json_block(
    'PU: "Cual es el valor desestacionalizado del IMACEC" (conf baja)',
    '{\n'
    '  <span class="k">"routing"</span>: { <span class="k">"intent"</span>: <span class="warn">"methodology"</span>, <span class="k">"confidence"</span>: <span class="warn">0.7521</span> },\n'
    '  <span class="k">"intents"</span>: { <span class="k">"calc_mode"</span>: <span class="warn">"original"</span> },  <span class="cm">// Rule02b: sa → prev_period</span>\n'
    '  <span class="k">"entities_normalized"</span>: { <span class="k">"indicator"</span>: <span class="ok">["imacec"]</span>, <span class="k">"seasonality"</span>: <span class="ok">["sa"]</span> }\n'
    '}'
)
T2 = card(2, "c2", "Variaciones de Frecuencia / Valores Desestacionalizados", "\n".join([
    row("R1 — PU Ejemplos", pu(
        "LOG:cual es la variación trimestral del PIB",
        "LOG:cual es la variación mensual del imacec",
        "LOG:cual es el valor desestacionalizado del IMACEC",
        "cual es la variación del pib con respecto al periodo anterior",
    )),
    row("R2 — PREDICT_URL", "<code>calc_mode=\"prev_period\"</code> (directo) o <code>seasonality=\"sa\"</code> cuando aplica; <code>calc_mode=\"yoy\"</code> para 'variación mensual' con conf baja"),
    row("R3 — INTENT_CLASSIFIER", "Para 'variación trimestral PIB': <code>calc_mode=prev_period, conf=0.9999</code>. Para 'desestacionalizado IMACEC': <code>intent=methodology, conf=0.75</code> (sesgo)"),
    row("R4 — Regla post_classifier", f'{pill("SÍ", "blue")} <code>Rule02_VariacionesDesest</code><br/>{T2_pseudo}', sep=True),
    row("R5 — Instrucción LLM", T2_llm),
    row("R6 — calc_mode final", pill("prev_period", "blue")),
    row("R7 — freq. final", "M (IMACEC) | Q (PIB)"),
    row("R8 — Clasificación real (log)", T2_log1 + T2_log2),
    row("R9 — Mejoras",
        mejora('"variación mensual IMACEC" produce <code>calc_mode=yoy</code> conf=0.77 (baja). Entrenar el clasificador con pares explícitos: "variación mensual" → <code>prev_period</code>. Rule02 puede eliminarse con esos ejemplos.') +
        obs('"con respecto al periodo anterior" es la única frase que produce <code>prev_period</code> directamente del clasificador (conf=0.99).')
    ),
    row("R10 — Eliminable", pill("Sí", "green") + " — si clasificador aprende prev_period para 'variación mensual/trimestral'"),
]))

# ── TIPO 3 — Validación Período Correcto del Indicador ───────────────────────
T3_pseudo = pseudo("PSEUDO-CÓDIGO — Rule03 + Rule04",
    '<span class="kw">IF</span> <span class="cond">indicator_ent == "imacec"</span>\n'
    '<span class="kw">AND</span> <span class="cond">frequency_ent != "m"</span>   <span class="cm">// IMACEC solo tiene frecuencia mensual</span>\n'
    '<span class="kw">THEN</span> <span class="act">ent.frequency_ent = "m"</span>\n\n'
    '<span class="cm">────────────────────────────────────────</span>\n'
    '<span class="kw">REGLA 4</span> — Rule04.redirect_pib_monthly_to_quarterly\n'
    '<span class="kw">IF</span> <span class="cond">indicator_ent == "pib"</span>\n'
    '<span class="kw">AND</span> <span class="cond">frequency_ent == "m"</span>   <span class="cm">// PIB no tiene datos mensuales</span>\n'
    '<span class="kw">THEN</span>\n'
    '  <span class="act">ent.frequency_ent  = "q"</span>\n'
    '  <span class="act">ent.period_ent     = []</span>\n'
    '  <span class="act">ent.req_form_cls   = "latest"</span>'
)
T3_llm = llm_block(
    "DISPARADOR — build_messages()",
    '<span class="cm">// calc_mode = "original" (default) → yoy_pct</span>\n'
    '<span class="fn">_build_metric_priority_instruction</span>(<span class="cond">"original"</span>)\n'
    '<span class="kw">+</span> <span class="fn">_build_annual_pib_completeness_instruction</span>(...)  '
    '<span class="cm">// si indicator=pib AND año pedido no publicado</span>\n'
    '<span class="kw">+</span> <span class="fn">_build_no_explicit_period_latest_instruction</span>(...)  '
    '<span class="cm">// si sin período explícito</span>\n'
    '<span class="kw">+</span> <span class="fn">_build_recommendation_length_instruction</span>()',
    '<span class="R">REGLA ESTRICTA DE REDACCION (yoy — por defecto):</span>\n'
    '1. Menciona el PERIODO analizado en el PRIMER PARRAFO.\n'
    '2. Reporta SOLO la variación yoy_pct como dato principal.\n'
    '<span class="P">PROHIBIDO incluir niveles (value)</span> o cifras de índice.\n'
    'Excepción: \'PIB en pesos\', \'PIB per cápita\', \'a precios corrientes\'.\n\n'
    '<span class="R">PIB ANUAL INCOMPLETO</span> (si año pedido &gt; latest_available[A]):\n'
    '\'Aún no se han publicado datos del PIB {AÑO}. El último dato disponible corresponde a {ULTIMO_PERIODO}.\'\n\n'
    '<span class="R">REGLA DE RECOMENDACIÓN</span> (siempre inyectada): oración única, mínimo 16 palabras.'
)
T3_log1 = json_block('PU: "cual es el valor del imacec del ultimo mes"',
    '{\n'
    '  <span class="k">"routing"</span>: { <span class="k">"intent"</span>: <span class="s">"value"</span>, <span class="k">"confidence"</span>: <span class="n">0.9997</span> },\n'
    '  <span class="k">"intents"</span>: { <span class="k">"calc_mode"</span>: <span class="ok">"original"</span>, <span class="k">"req_form"</span>: <span class="ok">"point"</span> },\n'
    '  <span class="k">"entities_normalized"</span>: { <span class="k">"indicator"</span>: <span class="ok">["imacec"]</span>, <span class="k">"frequency"</span>: <span class="ok">["m"]</span>,\n'
    '    <span class="k">"period"</span>: <span class="ok">["2026-04-01","2026-04-30"]</span>  <span class="cm">// "ultimo mes" normalizado</span> }\n'
    '}'
)
T3_log2 = json_block('PU: "Cuál fué el imacec de Marzo"',
    '{\n'
    '  <span class="k">"routing"</span>: { <span class="k">"confidence"</span>: <span class="n">0.9999</span> },\n'
    '  <span class="k">"entities_normalized"</span>: { <span class="k">"indicator"</span>: <span class="ok">["imacec"]</span>, <span class="k">"frequency"</span>: <span class="ok">["m"]</span>,\n'
    '    <span class="k">"period"</span>: <span class="ok">["2026-03-01","2026-03-31"]</span>  <span class="cm">// ✓ "Marzo" normalizado al año actual</span> }\n'
    '}'
)
T3 = card(3, "c3", "Validación Período Correcto del Indicador", "\n".join([
    row("R1 — PU Ejemplos", pu(
        "LOG:cual es el valor del imacec del ultimo mes",
        "LOG:cual fué el imacec de Marzo",
        "LOG:cual es el valor del pib del ultimo trimestre",
        "LOG:cual es el pib del primer trimestre del 2023",
        "LOG:cual es el valor del pib del 2023",
        "cual es el pib de mayo del 2026",
    )),
    row("R2 — PREDICT_URL", "<code>indicator=\"imacec\"</code> o <code>\"pib\"</code>; <code>frequency=\"m\"/\"q\"/\"a\"</code>; <code>calc_mode=\"original\"</code>"),
    row("R3 — INTENT_CLASSIFIER", "NER normaliza mes/trimestre/año → período ISO. IMACEC suele devolver <code>freq=m</code> correctamente; PIB puede devolver <code>freq=q</code> o necesitar corrección si el usuario dice 'mensual'"),
    row("R4 — Regla post_classifier", f'{pill("SÍ", "blue")} <code>Rule03</code> + <code>Rule04</code><br/>{T3_pseudo}', sep=True),
    row("R5 — Instrucción LLM", T3_llm),
    row("R6 — calc_mode final", pill("yoy (default)", "blue")),
    row("R7 — freq. final", "M (IMACEC) | Q/A (PIB)"),
    row("R8 — Clasificación real (log)", T3_log1 + T3_log2),
    row("R9 — Mejoras",
        mejora('Modelar frecuencia como metadato del catálogo: IMACEC.only_freq="m", PIB.min_freq="q". Si ingest.py consulta este metadato, Rule03 y Rule04 son redundantes.') +
        bug('"Cual es el imacec de Junio" → <code>intent=method, conf=0.98</code> → va a RAG. Agregar guardia en <code>ingest.py</code>: si intent="method" y NER tiene indicator+period → forzar ruta DATA.')
    ),
    row("R10 — Eliminable", pill("Sí", "green") + " — con metadato de frecuencia en catálogo"),
]))

# ── TIPO 4 — Crecimiento / PIB Real ──────────────────────────────────────────
T4_pseudo = pseudo("PSEUDO-CÓDIGO — Rule09 Desambiguación 'economía + años' / 'PIB real'",
    '<span class="cm">// Paso 1 — Economía con mención explícita de años → PIB anual</span>\n'
    '<span class="kw">IF</span> <span class="reg">ECONOMY_GROWTH_RE</span>.search(question)\n'
    '<span class="kw">AND</span> <span class="reg">YEAR_WORD_RE</span>.search(question)       <span class="cm">// "año","años"</span>\n'
    '<span class="kw">THEN</span>\n'
    '  <span class="act">ent.indicator_ent  = "pib"</span>\n'
    '  <span class="act">ent.frequency_ent  = "a"</span>\n'
    '  <span class="kw">IF</span> <span class="cond">activity_ent == "imacec"</span> <span class="kw">THEN</span> <span class="act">ent.activity_ent = None</span>\n\n'
    '<span class="cm">// Paso 2 — "PIB real" → clasificador devuelve IMACEC (sesgo severo)</span>\n'
    '<span class="kw">IF</span> <span class="reg">PIB_REAL_RE</span>.search(question)         <span class="cm">// r"\\bpib\\b.*\\breal|real.*\\bpib\\b"</span>\n'
    '<span class="kw">AND</span> <span class="cond">indicator_ent == "imacec"</span>\n'
    '<span class="kw">THEN</span>\n'
    '  <span class="act">ent.indicator_ent  = "pib"</span>\n'
    '  <span class="act">ent.frequency_ent  = "a" (si YEAR_WORD_RE) else "q"</span>\n'
    '  <span class="act">ent.calc_mode_cls  = "original"</span>\n'
    '  <span class="act">ent.price          = "co"</span>\n'
    '  <span class="act">ent.historical_floor_instruction = "REGLA PIB REAL: reportar value (nivel)"</span>'
)
T4_llm = llm_block(
    "DISPARADOR — build_messages()",
    '<span class="kw">if</span> <span class="cond">entities_ctx.get("historical_floor_instruction")</span>:\n'
    '  messages.append(<span class="fn">hist_floor</span>)  <span class="cm">// PIB real → reportar value</span>\n'
    '<span class="kw">+</span> <span class="fn">_build_metric_priority_instruction</span>(<span class="inj">"yoy"</span>)  <span class="cm">// para "cuánto creció la economía"</span>\n'
    '<span class="kw">+</span> <span class="fn">_build_economy_wording_instruction</span>(question, entities_ctx)\n'
    '  <span class="cm">// si "econom" in question → frase literal obligatoria en introducción</span>\n'
    '<span class="kw">+</span> <span class="fn">_build_no_explicit_period_latest_instruction</span>(...)  <span class="cm">// si sin período</span>\n'
    '<span class="kw">+</span> <span class="fn">_build_recommendation_length_instruction</span>()',
    '<span class="R">REGLA DE CONTINUIDAD PARA CONSULTAS DE ECONOMÍA (PIB):</span>\n'
    '«En la INTRODUCCIÓN incluye literalmente la frase \'El último dato disponible para el crecimiento de la economía, medida por el PIB,\'.»\n\n'
    '<span class="R">hist_floor instruction (PIB real):</span>\n'
    '«REGLA DE MAXIMA PRIORIDAD — SERIE ORIGINAL OBLIGATORIA: para PIB per cápita o PIB a precios corrientes, la cifra principal debe salir SIEMPRE del campo value (serie original).\n'
    '<span class="P">PROHIBIDO usar yoy_pct o pct</span> como dato principal salvo solicitud explícita de variación.»\n\n'
    '<span class="R">REGLA ESTRICTA DE REDACCION (yoy por defecto — crecimiento economía):</span>\n'
    'Reporta SOLO yoy_pct. <span class="P">PROHIBIDO incluir niveles (value).</span>'
)
T4_log1 = json_block('PU: "cuanto crecio la economia en los dos ultimos meses" — sesgo',
    '{\n'
    '  <span class="k">"entities_normalized"</span>: {\n'
    '    <span class="k">"indicator"</span>: <span class="warn">["imacec"]</span>,   <span class="cm">// ⚠ "economia" sin "años" → IMACEC mensual</span>\n'
    '    <span class="k">"frequency"</span>: <span class="warn">["m"]</span>,\n'
    '    <span class="k">"period"</span>:    <span class="warn">["2026-04-01","2026-04-30"]</span>  <span class="cm">// ⚠ "dos últimos meses" no parseado</span>\n'
    '  }\n'
    '}'
)
T4_log2 = json_block('PU: "cual es el pib real de los dos ultimos años" — SESGO SEVERO',
    '{\n'
    '  <span class="k">"entities_normalized"</span>: {\n'
    '    <span class="k">"indicator"</span>: <span class="warn">["imacec"]</span>,   <span class="cm">// ⚠ "pib real" → imacec (sesgo)</span>\n'
    '    <span class="k">"frequency"</span>: <span class="warn">["m"]</span>,        <span class="cm">// ⚠ debería ser "a"</span>\n'
    '    <span class="k">"period"</span>:    <span class="warn">["2026-04-01","2026-04-30"]</span>  <span class="cm">// ⚠ "dos últimos años" no extraído</span>\n'
    '  }\n'
    '}'
)
T4 = card(4, "c4", "Crecimiento / PIB Real", "\n".join([
    row("R1 — PU Ejemplos", pu(
        "LOG:cuanto crecio la economia en los dos ultimos meses",
        "LOG:cual es el pib real de los dos ultimos años",
        "LOG:Cuanto crecio la economia en los ultimos 5 años",
        "cuanto creció la economia en los ultimos 5 años",
    )),
    row("R2 — PREDICT_URL", "<code>calc_mode=\"yoy\"</code> para 'creció'; 'PIB real' → <code>indicator=imacec</code> (sesgo severo). 'economía' sin año → <code>indicator=imacec, freq=m</code>"),
    row("R3 — INTENT_CLASSIFIER", '"Cuanto crecio la economia en los ultimos 5 años": <code>calc_mode=yoy, conf=0.9999</code>, <code>indicator=imacec, freq=m</code> — Rule09 corrige a pib+a cuando aparece "años"'),
    row("R4 — Regla post_classifier", f'{pill("SÍ", "blue")} <code>Rule09_NivelesNominales</code> (sub-reglas economía+años y PIB real)<br/>{T4_pseudo}', sep=True),
    row("R5 — Instrucción LLM", T4_llm),
    row("R6 — calc_mode final", pill("yoy", "blue") + " (crecimiento) | " + pill("original", "blue") + " (PIB real nivel)"),
    row("R7 — freq. final", "A (con 'años') | Q (sin 'años')"),
    row("R8 — Clasificación real (log)", T4_log1 + T4_log2),
    row("R9 — Mejoras",
        bug('Sesgo SEVERO confirmado: "PIB real" → <code>indicator=imacec, frequency=m</code>. Agregar ejemplos de entrenamiento: "PIB real" → <code>indicator=pib</code>. El rango "dos últimos años/meses" tampoco se extrae.') +
        mejora('Ampliar <code>PIB_REAL_RE</code> con: "pib encadenado", "pib a precios de 2018", "producto real". Evaluar consolidar Rule09 con Rule04.')
    ),
    row("R10 — Eliminable", pill("Sí", "green") + " — con ejemplos de entrenamiento adicionales para 'PIB real' y 'economía+años'"),
]))

# ── TIPO 5 — Preguntas Fuera del Alcance ──────────────────────────────────────
T5_pseudo = pseudo("PSEUDO-CÓDIGO — Rule05.is_out_of_scope (cadena de decisiones)",
    '<span class="kw">IF</span> <span class="cond">question == ""</span> <span class="kw">THEN</span> <span class="act">return False</span>\n'
    '<span class="kw">IF</span> <span class="fn">Rule06_Calendario</span>.is_calendar_intent(question) <span class="kw">THEN</span> <span class="act">return False</span>\n'
    '<span class="kw">IF</span> <span class="reg">BLOCKLIST_RE</span>.search(question) <span class="kw">THEN</span> <span class="act">return True</span>  <span class="cm">// dólar, presidenta, TPM…</span>\n'
    '<span class="kw">IF</span> norm["activity"|"region"|"investment"] not empty <span class="kw">THEN</span> <span class="act">return False</span>\n'
    '<span class="kw">IF</span> norm["person"|"org"|"location"] not empty <span class="kw">THEN</span> <span class="act">return True</span>\n'
    '<span class="kw">IF</span> <span class="cond">context_label == "followup"</span> <span class="kw">AND</span> <span class="cond">prev_indicator in {"pib","imacec"}</span> <span class="kw">THEN</span> <span class="act">return False</span>\n'
    '<span class="kw">IF</span> <span class="reg">ALLOWLIST_RE</span>.search(question) <span class="kw">THEN</span> <span class="act">return False</span>   <span class="cm">// "pib","imacec","economía"…</span>\n'
    '<span class="kw">ELSE</span> <span class="act">return True</span>'
)
T5_log1 = json_block('PU: "cual es el valor del dolar observado"',
    '{\n'
    '  <span class="k">"entities_normalized"</span>: { <span class="k">"indicator"</span>: <span class="warn">["imacec"]</span> },  <span class="cm">// sesgo default</span>\n'
    '  <span class="k">"ruta_resultado"</span>: <span class="ok">"out_of_scope"</span>   <span class="cm">// ✓ BLOCKLIST intercepta "dólar"</span>\n'
    '}'
)
T5_log2 = json_block('PU: "quien es la presidenta del banco central" (conf baja)',
    '{\n'
    '  <span class="k">"routing"</span>: { <span class="k">"confidence"</span>: <span class="warn">0.5076</span> },   <span class="cm">// modelo confundido</span>\n'
    '  <span class="k">"entities_normalized"</span>: { <span class="k">"indicator"</span>: <span class="warn">["imacec"]</span> },\n'
    '  <span class="k">"ruta_resultado"</span>: <span class="ok">"out_of_scope"</span>   <span class="cm">// ✓ BLOCKLIST intercepta "presidenta"</span>\n'
    '}'
)
T5 = card(5, "c5", "Preguntas Fuera del Alcance", "\n".join([
    row("R1 — PU Ejemplos", pu(
        "LOG:quien es la presidenta del banco central",
        "LOG:cual es el valor del dolar observado",
        "cual es el valor de tipos de cambio nominal",
        "cuál es el IPSA hoy",
    )),
    row("R2 — PREDICT_URL", "Todas producen <code>indicator=imacec</code> (sesgo sistémico del clasificador)"),
    row("R3 — INTENT_CLASSIFIER", '"presidenta banco central": <code>intent=value conf=0.51</code> (modelo confundido); "dólar observado": <code>intent=value conf=0.9996</code>; NER siempre→ <code>imacec</code>'),
    row("R4 — Regla post_classifier", f'{pill("SÍ", "blue")} <code>Rule05_FueraDeAlcance</code> (RUTEO — en <code>ingest.py</code>)<br/>{T5_pseudo}', sep=True),
    row("R5 — Instrucción LLM", f'{pill("N/A", "gray")} — rutea a <code>scope_block</code> node. No llama a <code>response.py</code>.'),
    row("R6 — calc_mode final", pill("N/A", "gray")),
    row("R7 — freq. final", pill("N/A", "gray")),
    row("R8 — Clasificación real (log)", T5_log1 + T5_log2),
    row("R9 — Mejoras",
        obs('Esta regla es una <b>capa de seguridad crítica</b>. El sesgo sistémico (todas OOS → <code>imacec</code>) hace que la BLOCKLIST sea la única defensa real.') +
        mejora('Ampliar <code>BLOCKLIST_RE</code> con términos observados: "tipo de cambio", "IPC", "inflación", "IPOM", "IPSA".')
    ),
    row("R10 — Eliminable", pill("NO — mantener como capa de seguridad", "red")),
]))

# ── TIPO 6 — Calendario ───────────────────────────────────────────────────────
T6_pseudo = pseudo("PSEUDO-CÓDIGO — Rule06.is_calendar_intent",
    '<span class="kw">IF</span> <span class="reg">INTENT_RE</span>.search(question)\n'
    '  <span class="cm">// "calendario" | "cuándo se publica" | "cuándo sale"</span>\n'
    '  <span class="cm">// "próxima publicación" | "fecha … publicación"</span>\n'
    '  <span class="cm">// "próximo IMACEC|PIB|cuentas_nacionales"</span>\n'
    '<span class="kw">THEN</span> <span class="act">return True</span>  <span class="cm">// → ingest.py fuerza intent="method" → ruta RAG</span>'
)
T6_log = json_block('PU: "cual es la proxima fecha de publicación del IMACEC"',
    '{\n'
    '  <span class="k">"routing"</span>: { <span class="k">"intent"</span>: <span class="warn">"method"</span>, <span class="k">"confidence"</span>: <span class="warn">0.7868</span> },\n'
    '  <span class="k">"ruta_resultado"</span>: <span class="ok">"rag"</span>   <span class="cm">// ✓ Rule06 regex corrige el ruteo</span>\n'
    '}'
)
T6 = card(6, "c6", "Calendario de Publicación", "\n".join([
    row("R1 — PU Ejemplos", pu(
        "LOG:cual es la proxima fecha de publicación del IMACEC",
        "LOG:cual es la proxima fecha de publicacion del IMACEC",
        "cuándo se publica el próximo PIB regional",
    )),
    row("R2 — PREDICT_URL", "<code>intent=\"method\"</code> conf≈0.79 (no hay head 'calendar')"),
    row("R3 — INTENT_CLASSIFIER", "Mismos slots que metodología; Rule06 regex distingue por palabras clave como 'próxima fecha', 'cuándo se publica'"),
    row("R4 — Regla post_classifier", f'{pill("SÍ", "blue")} <code>Rule06_Calendario</code> (RUTEO — en <code>ingest.py</code>)<br/>{T6_pseudo}', sep=True),
    row("R5 — Instrucción LLM", f'{pill("N/A", "gray")} — va al nodo RAG de calendario. <code>response.py</code> no se invoca.'),
    row("R6 — calc_mode final", pill("N/A", "gray")),
    row("R7 — freq. final", pill("N/A", "gray")),
    row("R8 — Clasificación real (log)", T6_log),
    row("R9 — Mejoras", mejora('Agregar head <code>intent="calendar"</code> al clasificador JointBERT. Permite distinguir "qué es el IMACEC" (metodología) de "cuándo se publica" (calendario). Actualmente ambos → method, Rule06 resuelve por regex.')),
    row("R10 — Eliminable", pill("Sí", "green") + " — si el clasificador tiene head intent=\"calendar\""),
]))

# ── TIPO 7 — Contribución Individual IMACEC ──────────────────────────────────
T7_pseudo = pseudo("PSEUDO-CÓDIGO — Rule07.default_activity",
    '<span class="kw">IF</span> <span class="cond">indicator_ent == "imacec"</span>\n'
    '<span class="kw">AND</span> <span class="cond">activity_ent is None</span>   <span class="cm">// sin actividad específica por NER</span>\n'
    '<span class="kw">THEN</span> <span class="act">ent.activity_ent = "imacec"</span>   <span class="cm">// fallback: serie agregada IMACEC</span>'
)
T7_llm = llm_block(
    "DISPARADOR — build_messages()",
    '<span class="kw">if</span> <span class="cond">effective_calc_mode == "contribution"</span>\n'
    '    <span class="kw">and not</span> <span class="cond">is_specific_contribution_query</span>:\n'
    '  messages.append(<span class="fn">_build_metric_priority_instruction</span>(<span class="inj">"contribution"</span>))\n'
    '<span class="kw">if</span> <span class="cond">is_specific_contribution_query</span>:\n'
    '  messages.append(<span class="fn">_build_specific_contribution_directness_instruction</span>(question))\n'
    '<span class="kw">+</span> <span class="fn">_build_recommendation_length_instruction</span>()',
    '<span class="R">REGLA DE CONTRIBUCIÓN DIRECTA</span> — si "contribuyó [actividad] ... imacec|pib":\n'
    '«Responde de forma directa con ESA actividad y su valor para el período objetivo. No agregues ranking de otras actividades.\n'
    '<span class="O">FORMATO OBLIGATORIO:</span> reporta en puntos porcentuales (pp) y conserva el signo del dato.»\n\n'
    '<span class="R">REGLA DE RECOMENDACIÓN</span> (siempre inyectada): oración única, mínimo 16 palabras.'
)
T7_log = json_block('PU: "cuanto contribuyo la producción de bienes al imacec"',
    '{\n'
    '  <span class="k">"intents"</span>: { <span class="k">"calc_mode"</span>: <span class="ok">"contribution"</span>, <span class="k">"activity"</span>: <span class="ok">"specific"</span> },\n'
    '  <span class="k">"entities_normalized"</span>: {\n'
    '    <span class="k">"indicator"</span>: <span class="ok">["imacec"]</span>,  <span class="k">"frequency"</span>: <span class="ok">["m"]</span>,\n'
    '    <span class="k">"activity"</span>:  <span class="ok">["bienes"]</span>   <span class="cm">// ✓ NER extrae para IMACEC</span>\n'
    '  }\n'
    '}'
)
T7 = card(7, "c7", "Contribución Individual IMACEC", "\n".join([
    row("R1 — PU Ejemplos", pu(
        "LOG:cuanto contribuyo la producción de bienes al imacec",
        "cuánto contribuyó los servicios al imacec",
    )),
    row("R2 — PREDICT_URL", "<code>calc_mode=\"contribution\"</code>, <code>activity_cls=\"specific\"</code>, <code>activity_ent=\"bienes\"</code> (NER OK para IMACEC)"),
    row("R3 — INTENT_CLASSIFIER", "<code>activity=[specific, conf=0.998]</code>; NER extrae <code>activity=[\"bienes\"]</code> correctamente para IMACEC"),
    row("R4 — Regla post_classifier", f'{pill("SÍ", "blue")} <code>Rule07_ContribucionIndividual</code><br/>{T7_pseudo}', sep=True),
    row("R5 — Instrucción LLM", T7_llm),
    row("R6 — calc_mode final", pill("contribution", "blue")),
    row("R7 — freq. final", "M — mensual"),
    row("R8 — Clasificación real (log)", T7_log),
    row("R9 — Mejoras", mejora('Si el NER cubre todas las actividades del IMACEC con alta cobertura (bienes, minería, industria, servicios, comercio), Rule07 solo actúa como fallback para consultas agregadas. Aceptable mantener pero simplificable.')),
    row("R10 — Eliminable", pill("Sí", "green") + " — si NER cubre todas las actividades IMACEC"),
]))

# ── TIPO 8 — Actividades No Existentes en el Cuadro ──────────────────────────
T8_llm = llm_block(
    "FUNCIÓN response.py — _build_missing_activity_instruction()",
    '<span class="kw">if</span> <span class="cond">activity_cls == "specific"</span>\n'
    '  <span class="kw">AND</span> <span class="cond">requested_activity NOT IN available_set</span>:\n'
    '  messages.append(<span class="fn">_build_missing_activity_instruction</span>(entities_ctx, observations))\n'
    '<span class="cm">// Si activity_ent viene vacía (NER no extrajo nada):</span>\n'
    '<span class="fn">_build_prevalidated_missing_specific_activity_instruction</span>(entities_ctx, observations)',
    '<span class="R">REGLA ESTRICTA DE ACTIVIDAD FALTANTE:</span>\n'
    '«Esta actividad no se encuentra disponible en la Base de datos estadísticos para el indicador {PIB|IMACEC}.\n'
    '<span class="O">PRIMER PÁRRAFO:</span> "En [PERIODO], esta actividad no se encuentra disponible...".\n'
    '<span class="P">PROHIBIDO</span> actividad proxy/cercana por nombre.\n'
    '<span class="O">SEGUNDO PÁRRAFO:</span> EXACTAMENTE: "Las actividades disponibles en este cuadro son: " + lista.\n'
    '<span class="P">PROHIBIDO</span> reemplazar por PIB total ni inventar cifras.»\n\n'
    '<span class="R">VALIDACIÓN PREVIA</span> (activity vacía — NER no extrajo):\n'
    '«No debes inferir ni decidir una actividad alternativa. Responder literalmente: \'Esta actividad no se encuentra disponible...\'.»'
)
T8_log = json_block('PU: "cuanto contribuyo la producción de bienes al pib"',
    '{\n'
    '  <span class="k">"intents"</span>: { <span class="k">"calc_mode"</span>: <span class="ok">"contribution"</span>, <span class="k">"activity"</span>: <span class="s">"specific"</span> },\n'
    '  <span class="k">"entities_normalized"</span>: {\n'
    '    <span class="k">"indicator"</span>: <span class="ok">["pib"]</span>,  <span class="k">"frequency"</span>: <span class="ok">["q"]</span>,\n'
    '    <span class="k">"activity"</span>:  <span class="warn">[]</span>    <span class="cm">// NER no mapea "bienes" al cuadro PIB</span>\n'
    '  }\n'
    '}'
)
T8 = card(8, "c8", "Actividades No Existentes en el Cuadro PIB", "\n".join([
    row("R1 — PU Ejemplos", pu(
        "LOG:cuanto contribuyo la producción de bienes al pib",
        "cuánto contribuyó la pesca al pib",
    )),
    row("R2 — PREDICT_URL", "<code>calc_mode=\"contribution\"</code>, <code>activity_cls=\"specific\"</code>, <code>activity_ent=[]</code> (NER falla para PIB)"),
    row("R3 — INTENT_CLASSIFIER", "<code>activity=[specific, conf=0.983]</code>; NER extrae <code>activity=[]</code> porque 'bienes' no mapea al cuadro PIB"),
    row("R4 — Regla post_classifier", f'{pill("NO", "red")} — la detección ocurre en el catalog lookup del nodo DATA. Si <code>activity_ent</code> no resuelve a ninguna serie del cuadro PIB → llama <code>_build_missing_activity_instruction()</code>', sep=True),
    row("R5 — Instrucción LLM", T8_llm),
    row("R6 — calc_mode final", pill("N/A — sin serie", "gray")),
    row("R7 — freq. final", pill("N/A", "gray")),
    row("R8 — Clasificación real (log)", T8_log),
    row("R9 — Mejoras", mejora('Cuando la actividad existe en IMACEC pero no en PIB (ej. "bienes"), agregar sugerencia automática: "Para la actividad \'bienes\' puedes consultar el cuadro IMACEC por actividades." Requiere mapa de equivalencias IMACEC↔PIB.')),
    row("R10 — Eliminable", pill("Mejora de catálogo", "yellow") + " — mapa de equivalencias IMACEC↔PIB"),
]))

# ── TIPO 9 — Precios Corrientes / Niveles Nominales ──────────────────────────
T9_pseudo = pseudo("PSEUDO-CÓDIGO — Rule09.assign_price (4 capas)",
    '<span class="cm">// CAPA 1 — Precio explícito del clasificador</span>\n'
    '<span class="kw">IF</span> <span class="cond">price_ent in ("co", "enc")</span>\n'
    '<span class="kw">THEN</span> <span class="act">ent.price = price_ent</span>\n\n'
    '<span class="cm">// CAPA 2 — Nominal / precios corrientes</span>\n'
    '<span class="kw">IF</span> <span class="reg">NOMINAL_RE</span>.search(question)   <span class="cm">// "nominal", "precios corrientes"</span>\n'
    '<span class="kw">THEN</span> <span class="act">ent.price = "co"</span>\n\n'
    '<span class="cm">// CAPA 2b — "PIB real" (sesgo ya corregido arriba)</span>\n'
    '<span class="kw">IF</span> <span class="reg">PIB_REAL_RE</span>.search(question)\n'
    '<span class="kw">THEN</span> <span class="act">ent.price = "co", ent.calc_mode_cls = "original"</span>\n'
    '     <span class="act">ent.historical_floor_instruction = "REGLA PIB REAL: reportar value"</span>\n\n'
    '<span class="cm">// CAPA 3 — Nivel explícito</span>\n'
    '<span class="kw">IF</span> <span class="reg">LEVEL_RE</span>.search(question)   <span class="cm">// "nivel de la/del" + indicador</span>\n'
    '<span class="kw">THEN</span> <span class="act">ent.price = "co"</span>\n\n'
    '<span class="cm">// CAPA 4 — Fallback general</span>\n'
    '<span class="kw">ELSE</span> <span class="act">ent.price = "enc"</span>   <span class="cm">// volumen encadenado por defecto</span>'
)
T9_llm = llm_block(
    "DISPARADOR — build_messages()",
    '<span class="fn">_build_value_no_rescale_instruction</span>(question, entities_ctx)\n'
    '  <span class="cm">// si price="co" AND nominal|precios corrientes|pib en pesos|per capita in question</span>\n'
    '<span class="kw">+</span> <span class="fn">_build_original_series_force_instruction</span>(question, entities_ctx)\n'
    '  <span class="cm">// si per_capita OR precios_corrientes OR nivel_request</span>\n'
    '<span class="kw">+</span> <span class="fn">_build_no_explicit_period_latest_instruction</span>(...)  <span class="cm">// si sin período</span>\n'
    '<span class="kw">+</span> <span class="fn">_build_recommendation_length_instruction</span>()',
    '<span class="R">REGLA DE ESCALA PARA VALORES ORIGINALES:</span>\n'
    '«Conserva exactamente la escala de get_series_data (no multiplicar, no dividir). Solo redondea.\n'
    'Ejemplo: 57246,76 (miles de millones) → reporta 57.247 y NUNCA 57.247.000.\n'
    '<span class="O">OBLIGATORIO:</span> el bloque DATOS usa solo value; <span class="P">no uses yoy_pct ni pct.</span>»\n\n'
    '<span class="R">REGLA DE MAXIMA PRIORIDAD — SERIE ORIGINAL:</span>\n'
    '«Para PIB per cápita o a precios corrientes: cifra principal SIEMPRE del campo value.\n'
    '<span class="P">PROHIBIDO yoy_pct o pct</span> como dato principal salvo variación explícita.»'
)
T9_log = json_block('PU: "cuanto fue el consumo de hogares nominal en el ultimo trimestre"',
    '{\n'
    '  <span class="k">"entities_normalized"</span>: {\n'
    '    <span class="k">"indicator"</span>:  <span class="ok">["pib"]</span>,  <span class="k">"frequency"</span>: <span class="ok">["q"]</span>,\n'
    '    <span class="k">"investment"</span>: <span class="ok">["consumo"]</span>,\n'
    '    <span class="k">"price"</span>:      <span class="ok">["co"]</span>    <span class="cm">// ✓ "nominal" → co</span>\n'
    '  }\n'
    '}'
)
T9 = card(9, "c9", "Precios Corrientes / Niveles Nominales", "\n".join([
    row("R1 — PU Ejemplos", pu(
        "LOG:cuanto fueron las exportaciones nominales en el ultimo trimestre",
        "LOG:cual es el nivel del pib en el segundo trimestre del 2024",
        "LOG:cuanto fue el consumo de hogares nominal en el ultimo trimestre",
        "PIB per cápita de Chile en 2024",
    )),
    row("R2 — PREDICT_URL", "<code>calc_mode=\"original\"</code>; <code>price_ent=[]</code> para 'nivel' (NER no detecta); <code>price_ent=[\"co\"]</code> para 'nominal' (correcto)"),
    row("R3 — INTENT_CLASSIFIER", '"exportaciones nominales": <code>investment=[\"exportacion\"], price=[\"co\"]</code> ✓; "nivel del PIB": <code>price=[]</code> — NER no detecta "nivel" como price'),
    row("R4 — Regla post_classifier", f'{pill("SÍ", "blue")} <code>Rule09_NivelesNominales.assign_price</code> (4 capas con precedencia)<br/>{T9_pseudo}', sep=True),
    row("R5 — Instrucción LLM", T9_llm),
    row("R6 — calc_mode final", pill("original", "blue")),
    row("R7 — freq. final", "Q (trimestral) | A (anual)"),
    row("R8 — Clasificación real (log)", T9_log),
    row("R9 — Mejoras",
        mejora('Entrenar NER: "nominal" → <code>price_ent="co"</code> directamente (elimina CAPA 2). Actualmente inconsistente: "exportaciones nominales" a veces devuelve <code>investment=[]</code>.') +
        obs('<b>Inconsistencia NER:</b> "exportaciones nominales" produce <code>investment=[]</code> en una ejecución y <code>investment=["exportacion"]</code> en otra. Variabilidad no determinista.')
    ),
    row("R10 — Eliminable", pill("Capas 2-3", "yellow") + " — si NER detecta price_ent con alta cobertura"),
]))

# ── TIPO 10 — Participaciones ─────────────────────────────────────────────────
T10_pseudo = pseudo("PSEUDO-CÓDIGO — Rule10._matches (dos paths) + detect_share_intent",
    '<span class="cm">// ─── Path 1: clasificador ya produjo share ───────────────────────────</span>\n'
    '<span class="kw">IF</span> <span class="cond">calc_mode_cls == "share"</span>  <span class="cm">// conf típica ≥ 0.998</span>\n'
    '  <span class="kw">AND</span> <span class="cond">indicator_ent in ("pib", "")</span>  <span class="cm">// IMACEC excluido: no tiene series share</span>\n'
    '<span class="kw">THEN</span> → aplica (omite regex)\n'
    '\n'
    '<span class="cm">// ─── Path 2: fallback léxico (clasificador NO detectó share) ─────────</span>\n'
    '<span class="kw">ELIF</span> <span class="reg">INTENT_RE</span>.search(question)\n'
    '  <span class="cm">// "cuánto pesa" | "qué porcentaje" | "participación" | "peso del/en"</span>\n'
    '  <span class="kw">AND</span> <span class="cond">indicator_ent in ("pib", "")</span>\n'
    '  <span class="kw">AND</span> (  <span class="cond">investment_cls in ("specific","general")</span>\n'
    '      <span class="kw">OR</span> <span class="cond">investment_ent is not None</span>  )\n'
    '<span class="kw">THEN</span> → aplica\n'
    '\n'
    '<span class="cm">// ─── Efecto (ambos paths) ────────────────────────────────────────────</span>\n'
    '<span class="act">ent.calc_mode_cls  = "share"</span>\n'
    '<span class="act">ent.frequency_ent  = "a"</span>      <span class="cm">// anual — convención BCCh</span>\n'
    '<span class="act">ent.price_ent      = "co"</span>     <span class="cm">// precios corrientes — convención BCCh</span>\n'
    '<span class="kw">IF</span> <span class="cond">investment_cls == "none"</span> <span class="kw">THEN</span> <span class="act">ent.investment_cls = "general"</span>'
)
T10_llm = llm_block(
    "DISPARADOR — build_messages()",
    '<span class="kw">if</span> <span class="cond">effective_calc_mode == "share"</span>:\n'
    '  messages.append(<span class="fn">_build_metric_priority_instruction</span>(<span class="inj">"share"</span>))\n'
    '<span class="kw">+</span> <span class="fn">_build_no_explicit_period_latest_instruction</span>(...)  <span class="cm">// si sin período</span>\n'
    '<span class="kw">+</span> <span class="fn">_build_recommendation_length_instruction</span>()',
    '<span class="R">REGLA ESTRICTA DE REDACCION PARA PARTICIPACIONES (% SOBRE EL PIB):</span>\n'
    '1. Menciona el PERIODO en el PRIMER PÁRRAFO.\n'
    '2. Métrica principal: value en pp. Redacción: "representó <b>X,X pp</b> del PIB".\n'
    '<span class="P">PROHIBIDO usar \'%\' o \'por ciento\'</span> para la métrica principal; usa SIEMPRE \'pp\'.\n'
    '<span class="P">PROHIBIDO hablar de \'variación\'</span>.\n'
    'No uses yoy_pct ni pct salvo solicitud explícita de variación.'
)
T10_log1 = json_block('PU: "cuanto pesa el consumo en el pib" — Path 2 (fallback léxico)',
    '{\n'
    '  <span class="k">"routing"</span>: { <span class="k">"intent"</span>: <span class="s">"value"</span>, <span class="k">"confidence"</span>: <span class="n">0.9997</span> },\n'
    '  <span class="k">"intents"</span>: { <span class="k">"calc_mode"</span>: <span class="warn">"original"</span> },  <span class="cm">// clasificador NO detecta share → Path 2 activa Rule10</span>\n'
    '  <span class="k">"entities_normalized"</span>: { <span class="k">"indicator"</span>: <span class="ok">["pib"]</span>, <span class="k">"frequency"</span>: <span class="warn">["q"]</span>,\n'
    '    <span class="k">"investment"</span>: <span class="ok">["consumo"]</span> }\n'
    '}  <span class="cm">// → Rule10 Path 2: INTENT_RE match + investment_cls=general → freq=a, price=co</span>'
)
T10_log2 = json_block('PU: "cual es la participacion de la inversion en chile" — Path 1 (clasificador)',
    '{\n'
    '  <span class="k">"routing"</span>: { <span class="k">"intent"</span>: <span class="s">"value"</span>, <span class="k">"confidence"</span>: <span class="n">0.9995</span> },\n'
    '  <span class="k">"intents"</span>: { <span class="k">"calc_mode"</span>: <span class="ok">"share"</span>, <span class="k">"confidence"</span>: <span class="n">0.9988</span>,\n'
    '    <span class="k">"investment"</span>: <span class="ok">"general"</span>, <span class="k">"req_form"</span>: <span class="s">"latest"</span> },\n'
    '  <span class="k">"entities_normalized"</span>: {}\n'
    '}  <span class="cm">// → Rule10 Path 1: calc_mode_cls=="share" + indicator vacío → freq=a, price=co</span>'
)
T10_log3 = json_block('PU: "cuanto pesa la inversión en chile" — Path 1 (log run_detail_20260504)',
    '{\n'
    '  <span class="k">"routing"</span>: { <span class="k">"intent"</span>: <span class="s">"value"</span>, <span class="k">"confidence"</span>: <span class="n">0.9996</span> },\n'
    '  <span class="k">"intents"</span>: { <span class="k">"calc_mode"</span>: <span class="ok">"share"</span>, <span class="k">"confidence"</span>: <span class="n">0.9992</span>,\n'
    '    <span class="k">"investment"</span>: <span class="ok">"general"</span> },\n'
    '  <span class="k">"entities_normalized"</span>: { <span class="k">"investment"</span>: <span class="ok">["inversion"]</span> }\n'
    '}  <span class="cm">// → Rule10 Path 1 activo desde 2026-05-04</span>'
)
T10 = card(10, "c10", "Participaciones (% del PIB)", "\n".join([
    row("R1 — PU Ejemplos", pu(
        "LOG:cuanto pesa el consumo en el pib",
        "LOG:cual es la participacion de la inversion en chile",
        "LOG:cuanto pesa la inversión en chile",
        "Qué porcentaje del PIB son las exportaciones",
    )),
    row("R2 — PREDICT_URL",
        '<b>Path 1</b> — <code>calc_mode="share"</code> ya producido por el clasificador (conf≥0.998): '
        '"participacion de la inversión", "cuánto pesa la inversión" → Rule10 aplica freq=a+price=co sin regex.<br/>'
        '<b>Path 2</b> — <code>calc_mode="original"</code>: "cuánto pesa el consumo" → Rule10 detecta por regex + contexto inversión.'
    ),
    row("R3 — INTENT_CLASSIFIER",
        '<b>Path 1</b>: <code>calc_mode=share, conf=0.998–0.999</code> para frases directas con "participación"/"pesa la inversión".<br/>'
        '<b>Path 2</b>: <code>calc_mode=original/yoy</code> para frases donde el clasificador no detecta share → Rule10 fallback léxico.'
    ),
    row("R4 — Regla post_classifier", f'{pill("SÍ", "blue")} <code>Rule10_Participaciones</code> — dos paths en <code>_matches()</code><br/>{T10_pseudo}', sep=True),
    row("R5 — Instrucción LLM", T10_llm),
    row("R6 — calc_mode final", pill("share", "blue") + " (siempre — vía Path 1 o Path 2)"),
    row("R7 — freq. final", "A — anual (forzado por Rule10 en ambos paths — convención BCCh)"),
    row("R8 — Clasificación real (log)", T10_log1 + T10_log2 + T10_log3),
    row("R9 — Mejoras",
        obs('<b>Path 1 implementado (2026-05-04):</b> cuando <code>calc_mode_cls=="share"</code> llega del clasificador, '
            'Rule10 confía directamente sin requerir regex. Cubre frases sin keywords exactas: '
            '"cual es la proporción del consumo", "dame la participación de la FBCF".') +
        obs('Rule10 <b>no puede eliminarse</b>: el clasificador nunca produce <code>freq=a</code> ni <code>price=co</code>. '
            'Esos parámetros son conocimiento de negocio BCCh, no entidades de texto.') +
        mejora('Para cobertura total del Path 1: agregar al clasificador ejemplos de variantes '
               'sin keywords INTENT_RE ("proporción", "cuánto representa", "parte del PIB").')
    ),
    row("R10 — Eliminable", pill("NO", "red") + " — asigna freq=a y price=co que el clasificador nunca emite. "
        "Solo la lógica de <i>detección</i> puede reducirse con más training data."),
]))

# ── TIPO 11 — Actividades de Variación Trimestral ────────────────────────────
T11 = card(11, "c11", "Actividades de Variación Trimestral (PIB Gasto)", "\n".join([
    row("R1 — PU Ejemplos", pu(
        "cuánto varió el consumo en el último trimestre",
        "cómo evolucionó la inversión en el 3T 2025",
        "variación del gasto en el último año",
    )),
    row("R2 — PREDICT_URL", "<code>calc_mode=\"yoy\"</code>, <code>investment_cls=\"specific\"</code>, <code>investment_ent=\"consumo\"/\"inversion\"</code>"),
    row("R3 — INTENT_CLASSIFIER", "NER extrae <code>investment</code> con buena cobertura para componentes del gasto (consumo, inversión, exportaciones, importaciones)"),
    row("R4 — Regla post_classifier", f'{pill("SÍ parcialmente", "yellow")} — Rule09 asigna price="enc" por defecto; si hay "nominal" → "co". Ninguna regla específica para este tipo', sep=True),
    row("R5 — Instrucción LLM",
        llm_block("DISPARADOR — build_messages()",
            '<span class="fn">_build_metric_priority_instruction</span>(<span class="inj">"yoy"</span>)  <span class="cm">// default</span>\n'
            '<span class="kw">+</span> <span class="fn">_build_no_explicit_period_latest_instruction</span>(...)  <span class="cm">// si sin período</span>\n'
            '<span class="kw">+</span> <span class="fn">_build_recommendation_length_instruction</span>()',
            '<span class="R">REGLA ESTRICTA DE REDACCION (yoy):</span>\n'
            'Reporta SOLO yoy_pct. <span class="P">PROHIBIDO niveles (value).</span>\n'
            'Excepción explícita: \'PIB en pesos\', \'a precios corrientes\'.'
        )
    ),
    row("R6 — calc_mode final", pill("yoy (default)", "blue")),
    row("R7 — freq. final", "Q (trimestral) | A (anual)"),
    row("R8 — Clasificación real (log)", obs("Sin PU unitaria definida en logs del 2026-05-04. El tipo se infiere del código. Cobertura del clasificador es buena para componentes de demanda interna.")),
    row("R9 — Mejoras", mejora('Definir PU de prueba en <code>qa/questions.txt</code> para este tipo y verificar NER de investment con variantes como "gasto de gobierno", "gasto público", "consumo del gobierno".')),
    row("R10 — Eliminable", pill("N/A", "gray") + " — no tiene regla dedicada"),
]))

# ── TIPO 12 — PIB Regional ────────────────────────────────────────────────────
T12_pseudo = pseudo("PSEUDO-CÓDIGO — Rule14.force_yoy",
    '<span class="kw">IF</span> <span class="cond">indicator_ent == "pib"</span>\n'
    '<span class="kw">AND</span> <span class="cond">region_cls == "specific"</span>\n'
    '<span class="kw">AND</span> <span class="cond">region_ent is not None</span>\n'
    '<span class="kw">AND</span> <span class="cond">calc_mode_cls == "original"</span>\n'
    '<span class="kw">AND</span> <span class="cond">req_form_cls == "point"</span>\n'
    '<span class="kw">AND NOT</span> <span class="reg">LEVEL_HINTS_RE</span>.search(question)  <span class="cm">// sin "monto","nivel","pesos"…</span>\n'
    '<span class="kw">THEN</span> <span class="act">ent.calc_mode_cls = "yoy"</span>\n'
    '  <span class="cm">// Convención BCCh: PIB regional → variación interanual por defecto</span>'
)
T12_llm = llm_block(
    "DISPARADOR — build_messages()",
    '<span class="fn">_build_metric_priority_instruction</span>(<span class="inj">"yoy"</span>)  <span class="cm">// Rule14 fuerza yoy</span>\n'
    '<span class="kw">+</span> <span class="fn">_build_no_explicit_period_latest_instruction</span>(...)  <span class="cm">// si sin período</span>\n'
    '<span class="kw">+</span> <span class="fn">_build_recommendation_length_instruction</span>()',
    '<span class="R">REGLA ESTRICTA DE REDACCION (yoy):</span>\n'
    'Reporta SOLO yoy_pct. <span class="P">PROHIBIDO niveles (value).</span>\n'
    'Excepción: \'PIB en pesos\', \'a precios corrientes\', \'PIB per cápita\'.'
)
T12_log = json_block('PU: "cual es el pib de la región de los lagos el 2022"',
    '{\n'
    '  <span class="k">"routing"</span>: { <span class="k">"intent"</span>: <span class="s">"value"</span>, <span class="k">"confidence"</span>: <span class="n">0.9998</span> },\n'
    '  <span class="k">"intents"</span>: { <span class="k">"calc_mode"</span>: <span class="warn">"original"</span>, <span class="k">"region"</span>: <span class="ok">"specific"</span> },  <span class="cm">// Rule14 cambia a yoy</span>\n'
    '  <span class="k">"entities_normalized"</span>: { <span class="k">"indicator"</span>: <span class="ok">["pib"]</span>, <span class="k">"frequency"</span>: <span class="ok">["a"]</span>,\n'
    '    <span class="k">"region"</span>: <span class="ok">["los_lagos"]</span>, <span class="k">"period"</span>: <span class="ok">["2022-01-01","2022-12-31"]</span> }\n'
    '}'
)
T12 = card(12, "c12", "PIB Regional", "\n".join([
    row("R1 — PU Ejemplos", pu(
        "LOG:cual es el pib de la región de los lagos el 2022",
        "que región ha tenido el crecimiento más alto del pib en el último año",
        "cual es el pib de la región de Santiago",
    )),
    row("R2 — PREDICT_URL", "<code>calc_mode=\"original\"</code>, <code>region_cls=\"specific\"</code>, <code>region_ent=\"los_lagos\"</code>"),
    row("R3 — INTENT_CLASSIFIER", "NER extrae región explícitamente con buena cobertura cuando se menciona el nombre. <code>region=[specific, conf=0.999]</code>"),
    row("R4 — Regla post_classifier", f'{pill("SÍ", "blue")} <code>Rule14_PibRegionalDefaultYoY</code><br/>{T12_pseudo}', sep=True),
    row("R5 — Instrucción LLM", T12_llm),
    row("R6 — calc_mode final", pill("yoy", "blue") + " (forzado por Rule14)"),
    row("R7 — freq. final", "A — anual (convención BCCh)"),
    row("R8 — Clasificación real (log)", T12_log),
    row("R9 — Mejoras", mejora('Entrenar el clasificador con la convención BCCh: preguntas de PIB regional → <code>calc_mode="yoy"</code> por defecto. Si el modelo aprende esto, Rule14 puede eliminarse.')),
    row("R10 — Eliminable", pill("Sí", "green") + " — con convención BCCh en entrenamiento del clasificador"),
]))

# ── TIPO 13 — Datos Históricos ───────────────────────────────────────────────
T13_pseudo = pseudo("PSEUDO-CÓDIGO — Rule13.apply_floor",
    '<span class="kw">IF</span> <span class="cond">indicator_ent == "imacec"</span>\n'
    '<span class="kw">AND</span> <span class="cond">period_ent[0].year &lt; 1996</span>\n'
    '<span class="kw">THEN</span>\n'
    '  <span class="act">ent.period_ent = rewrite_to_floor(period_ent, floor=1996)</span>\n'
    '  <span class="act">ent.historical_floor_instruction = "IMACEC: solo hay datos desde 1996"</span>\n\n'
    '<span class="cm">────────────────────────────────────────</span>\n'
    '<span class="kw">IF</span> <span class="cond">indicator_ent == "pib"</span>\n'
    '<span class="kw">AND</span> <span class="cond">period_ent[0].year &lt; 1960</span>\n'
    '<span class="kw">THEN</span>\n'
    '  <span class="act">ent.period_ent = rewrite_to_floor(period_ent, floor=1960)</span>\n'
    '  <span class="act">ent.hist = 1  (si año &lt; 1996)</span>\n'
    '  <span class="act">ent.historical_floor_instruction = "PIB: datos empalmados desde 1960"</span>'
)
T13_llm = llm_block(
    "DISPARADOR — build_messages()",
    '<span class="kw">if</span> <span class="cond">entities_ctx.get("historical_floor_instruction")</span>:\n'
    '  messages.append(<span class="fn">hist_floor</span>)  <span class="cm">// floor desde Rule13</span>\n'
    '<span class="kw">+</span> <span class="fn">_build_recommendation_length_instruction</span>()',
    '<span class="R">hist_floor instruction:</span>\n'
    '«REGLA DE DISPONIBILIDAD HISTÓRICA: el indicador {IND} tiene datos empalmados desde {AÑO}.\n'
    'Debes indicarlo explícitamente si el período solicitado es anterior a esa fecha.\n'
    '<span class="O">OBLIGATORIO:</span> llama get_series_data con frequency=\'A\' para obtener TODOS los registros del rango.\n'
    'Reporta la VARIACIÓN INTERANUAL (yoy_pct) de cada año del rango.\n'
    '<span class="P">ESTÁ PROHIBIDO afirmar</span> "no dispongo de los valores" o "no tengo cargados los datos".»'
)
T13_log = json_block('PU: "cual es el pib de chile desde 1900 en adelante"',
    '{\n'
    '  <span class="k">"intents"</span>: { <span class="k">"req_form"</span>: <span class="ok">"range"</span> },\n'
    '  <span class="k">"entities_normalized"</span>: { <span class="k">"indicator"</span>: <span class="ok">["pib"]</span>, <span class="k">"frequency"</span>: <span class="ok">["a"]</span>,\n'
    '    <span class="k">"period"</span>: <span class="warn">["1900-01-01","1900-12-31"]</span>  <span class="cm">// ⚠ rango abierto no parseado</span> }\n'
    '}'
)
T13 = card(13, "c13", "Consultas de Datos Históricos", "\n".join([
    row("R1 — PU Ejemplos", pu(
        "cual es el pib de chile desde 1900 en adelante",
        "cual es el valor del pib de 1961 a 1970",
        "entregame los valores del imacec de 1997",
    )),
    row("R2 — PREDICT_URL", "<code>req_form=\"range\"</code>, <code>frequency=\"a\"</code>; 'desde 1900 en adelante' → <code>period=[\"1900-01-01\",\"1900-12-31\"]</code> (rango abierto no parseado)"),
    row("R3 — INTENT_CLASSIFIER", "Para rangos explícitos (1961 a 1970): <code>period=[\"1961-01-01\",\"1970-12-31\"]</code> ✓. Para rango abierto 'en adelante': solo un año"),
    row("R4 — Regla post_classifier", f'{pill("SÍ", "blue")} <code>Rule13_Historicos</code><br/>{T13_pseudo}', sep=True),
    row("R5 — Instrucción LLM", T13_llm),
    row("R6 — calc_mode final", pill("Depende del clasificador", "gray") + " — A (anual)"),
    row("R7 — freq. final", "A — anual"),
    row("R8 — Clasificación real (log)", T13_log),
    row("R9 — Mejoras",
        obs('El NER no parsea "desde X en adelante" como rango abierto. Produce <code>period=["1900-01-01","1900-12-31"]</code> sin extremo superior.') +
        mejora('En el normalizador de períodos: detectar patrón "desde YYYY en adelante" → <code>period=[YYYY, today()]</code>. Si <code>req_form="range"</code> y solo hay un año, inferir extremo superior = fecha actual.')
    ),
    row("R10 — Eliminable", pill("Parcialmente", "yellow") + " — mejor como metadato de disponibilidad en catálogo"),
]))

# ── TIPO 14 — Saludos ────────────────────────────────────────────────────────
T14_pseudo = pseudo("PSEUDO-CÓDIGO — RuleGreeting.is_greeting",
    '<span class="kw">IF</span> <span class="reg">GREETING_RE</span>.match(question.strip())\n'
    '  <span class="cm">// Regex: ^(token_saludo)([,!?¡¿ ]*token_saludo)*$</span>\n'
    '  <span class="cm">// Tokens: "hola","hey","buenos días","cómo estás","gracias"…</span>\n'
    '  <span class="bug">⚠ BUG: requiere que TODA la frase sean tokens de saludo</span>\n'
    '  <span class="cm">// "hola como estas" → FALLA porque "como estas" no está en lista</span>\n'
    '<span class="kw">THEN</span> <span class="act">return True</span>  <span class="cm">// → ingest.py → greeting_node</span>\n'
    '<span class="kw">ELSE</span> <span class="act">return False</span> <span class="cm">// → Rule05 → out_of_scope</span>'
)
T14 = card(14, "c14", "Saludos", "\n".join([
    row("R1 — PU Ejemplos", pu(
        "LOG:hola como estas",
        "Hola me llamo Hernan",
        "buenos días",
    )),
    row("R2 — PREDICT_URL", "<code>intent=\"other\"</code>, <code>macro=0</code>, <code>confidence≈0.92</code>; NER → <code>indicator=imacec</code> (sesgo)"),
    row("R3 — INTENT_CLASSIFIER", '"hola": <code>intent=other, conf=0.92, macro=0</code>. NER siempre devuelve <code>imacec</code> como sesgo default'),
    row("R4 — Regla post_classifier", f'{pill("SÍ", "blue")} <code>RuleGreeting</code> (RUTEO — en <code>ingest.py</code>)<br/>{T14_pseudo}', sep=True),
    row("R5 — Instrucción LLM", f'{pill("N/A", "gray")} — va al <code>greeting_node</code> con mensaje fijo. <code>response.py</code> no se invoca.'),
    row("R6 — calc_mode final", pill("N/A", "gray")),
    row("R7 — freq. final", pill("N/A", "gray")),
    row("R8 — Clasificación real (log)", json_block(
        'PU: "hola como estas" ← BUG CONFIRMADO',
        '{\n'
        '  <span class="k">"routing"</span>: { <span class="k">"intent"</span>: <span class="s">"other"</span>, <span class="k">"confidence"</span>: <span class="n">0.9225</span>, <span class="k">"macro"</span>: <span class="n">0</span> },\n'
        '  <span class="k">"entities_normalized"</span>: { <span class="k">"indicator"</span>: <span class="warn">["imacec"]</span> },\n'
        '  <span class="k">"ruta_resultado"</span>: <span class="warn">"out_of_scope"</span>  <span class="cm">// ⚠ debería ser "greeting"</span>\n'
        '}'
    )),
    row("R9 — Mejoras",
        bug('"hola como estas" → <code>out_of_scope</code>. Corrección: simplificar <code>GREETING_RE</code> a: si la pregunta empieza con (hola|hey|buenos|buenas|buen dia) → is_greeting = True. Alternativamente, entrenar head <code>intent="greeting"</code> en el clasificador.') +
        mejora('Head <code>intent="greeting"</code> en clasificador cubriría "hola Hernan, cómo vas", "buenas", "ey!", etc. Elimina la dependencia de regex para saludos.')
    ),
    row("R10 — Eliminable", pill("Sí", "green") + " — con head intent=\"greeting\" en clasificador"),
]))

# ── Tabla resumen ─────────────────────────────────────────────────────────────
RESUMEN_ROWS = [
    ("Rule01.force_general", pill("SÍ","blue"), "Bug activo — condición imposible", "_build_metric_priority_instruction(contribution)", "—", "Corregir predicado: eliminar AND investment_cls=='specific'", pill("No aún","red")),
    ("Rule01.demanda_interna", pill("SÍ","blue"), "NER gap — no reconoce demanda_interna", "_build_metric_priority_instruction(contribution)", "Log OK", "Entrenar NER con entidad demanda_interna", pill("Sí","green")),
    ("Rule02.natural_freq", pill("SÍ","blue"), "Clasificador: 'var. mensual/trimestral' → yoy", "_build_metric_priority_instruction(prev_period)", "'var. trimestral PIB' → prev_period directo ✓", "Ampliar ejemplos entrenamiento para prev_period", pill("Sí","green")),
    ("Rule02.sa_implies", pill("SÍ","blue"), "Inferencia semántica: sa → prev_period", "_build_metric_priority_instruction(prev_period)", "'desest. IMACEC' → original+sa, conf=0.75", "Entrenar head explícito para prev_period desest.", pill("Sí","green")),
    ("Rule03.force_monthly", pill("SÍ","blue"), "Dominio: IMACEC=solo mensual", "Default yoy_pct", "Rara vez falla (NER suele freq=m)", "Metadato catálogo: IMACEC.only_freq='m'", pill("Sí","green")),
    ("Rule04.pib→quarterly", pill("SÍ","blue"), "Dominio: PIB no mensual", "Default yoy_pct", "—", "Metadato catálogo: PIB.min_freq='q'", pill("Sí","green")),
    ("Rule05.is_oos", pill("SÍ","blue"), "Seguridad + sesgo NER: OOS→imacec", "N/A (scope_block)", "'dólar'→imacec; 'presidenta' conf=0.51", "Mantener. Ampliar BLOCKLIST.", pill("NO","red")),
    ("Rule06.calendario", pill("SÍ","blue"), "Intent gap: no hay head 'calendar'", "N/A (RAG)", "'próxima fecha' → method conf=0.79", "Head intent='calendar' en clasificador", pill("Sí","green")),
    ("Rule07.default_activity", pill("SÍ","blue"), "NER gap: actividad implícita en IMACEC", "_build_metric_priority_instruction(contribution)", "'bienes al IMACEC' → activity=['bienes'] ✓", "Ampliar cobertura NER actividades IMACEC", pill("Sí","green")),
    ("Rule09.assign_price", pill("SÍ","blue"), "NER gap: 'nominal' a veces no produce price_ent", "_build_value_no_rescale + _build_original_series_force", "'consumo nominal' → price=['co'] ✓", "Entrenar NER: 'nominal'→price_ent='co'", pill("Capas 2-3","yellow")),
    ("Rule09.economy_growth_years", pill("SÍ","blue"), "Sesgo: 'economía+años' → IMACEC mensual", "_build_economy_wording_instruction", "'economía dos últimos años' → imacec+m ⚠", "Ejemplos entrenamiento: economía+año→pib+a", pill("Sí","green")),
    ("Rule09.pib_real", pill("SÍ","blue"), "Sesgo severo: 'PIB real' → imacec+m", "historical_floor_instruction (PIB REAL: value)", "'PIB real dos últimos años' → imacec+m ⚠", "Ejemplos entrenamiento: 'PIB real'→pib", pill("Sí","green")),
    ("Rule10.share", pill("SÍ","blue"), "Intent gap PARCIAL: 'cuánto pesa' → original", "_build_metric_priority_instruction(share)", "'pesa inversión' → share ✓; 'pesa consumo' → original ⚠", "Ampliar ejemplos 'share' en clasificador", pill("Parcialmente","yellow")),
    ("Rule13.historicos", pill("SÍ","blue"), "NER gap: rango abierto 'desde X'", "historical_floor_instruction", "'desde 1900' → period=['1900-01-01','1900-12-31'] ⚠", "Normalizador: 'desde YYYY en adelante'→[YYYY, today]", pill("Parcialmente","yellow")),
    ("Rule14.pib_regional_yoy", pill("SÍ","blue"), "Convención BDE: PIB regional→yoy default", "Default yoy_pct", "Región detectada cuando explícita ✓", "Convención BDE en entrenamiento", pill("Sí","green")),
    ("RuleGreeting", pill("SÍ","blue"), "Bug: regex no cubre saludos compuestos", "N/A (greeting_node)", "'hola como estas' → out_of_scope ⚠", "Ampliar GREETING_RE O head intent='greeting'", pill("Sí","green")),
]

def resumen_row(cols):
    return "<tr>" + "".join(f"<td>{c}</td>" for c in cols) + "</tr>"

RESUMEN = f"""
<div class="summary-section">
  <h2>Tabla Resumen — Reglas · Tipo de Problema · LLM Instrucción · Solución</h2>
  <table class="sum-table">
    <thead>
      <tr>
        <th>Regla</th><th>Post Classifier</th><th>Tipo de problema</th>
        <th>Instrucción LLM inyectada</th><th>Evidencia log</th>
        <th>Solución propuesta</th><th>Eliminable</th>
      </tr>
    </thead>
    <tbody>
      {"".join(resumen_row(r) for r in RESUMEN_ROWS)}
    </tbody>
  </table>
</div>

<div class="arch-box" style="margin-top:32px; border-left-color:#dc2626">
  <h2 style="color:#dc2626">Conclusiones y Prioridades de Acción</h2><br/>
  <p><b>1. Bugs que corregir ahora (sin reentrenamiento):</b><br/>
    &nbsp;&nbsp;• <code>Rule01.force_general</code>: condición imposible — la regla nunca activa. Corregir el predicado.<br/>
    &nbsp;&nbsp;• <code>RuleGreeting</code>: "hola como estas" → <code>out_of_scope</code>. Simplificar <code>GREETING_RE</code>.<br/>
    &nbsp;&nbsp;• <code>ingest.py</code>: agregar guardia para <code>intent="method" + NER(indicator+period)</code> → forzar ruta DATA.
  </p><br/>
  <p><b>2. Gaps del clasificador confirmados con logs reales (requieren reentrenamiento):</b><br/>
    &nbsp;&nbsp;• <code>share</code>: parcialmente dependiente de Rule10 — "cuánto pesa X" a veces → original.<br/>
    &nbsp;&nbsp;• <code>prev_period</code>: "var. trimestral PIB" ya produce prev_period ✓; "desest. IMACEC" → original+sa (Rule02b).<br/>
    &nbsp;&nbsp;• <code>calendar</code>: "próxima fecha de publicación" → method conf=0.79 (Rule06 regex).<br/>
    &nbsp;&nbsp;• "PIB real" → <code>indicator=imacec</code> (sesgo severo, Rule09).
  </p><br/>
  <p><b>3. LLM instructions en response.py (cadena de inyección por calc_mode):</b><br/>
    &nbsp;&nbsp;• <code>contribution</code> → <code>_build_metric_priority_instruction("contribution")</code> = reglas de pp, signo y ranking.<br/>
    &nbsp;&nbsp;• <code>prev_period</code> → <code>_build_metric_priority_instruction("prev_period")</code> = solo pct, prohibido yoy_pct.<br/>
    &nbsp;&nbsp;• <code>share</code> → <code>_build_metric_priority_instruction("share")</code> = value en pp, prohibido "%".<br/>
    &nbsp;&nbsp;• PIB real/históricos → <code>historical_floor_instruction</code> como mensaje de sistema adicional.<br/>
    &nbsp;&nbsp;• Siempre: <code>_build_recommendation_length_instruction()</code>.
  </p><br/>
  <p><b>4. Capa de seguridad (mantener siempre):</b><br/>
    &nbsp;&nbsp;• <code>Rule05</code> BLOCKLIST: todas las OOS producen <code>indicator=imacec</code>. El sesgo es sistémico.
  </p>
</div>
"""

# ── MINUTA DE REUNIÓN ────────────────────────────────────────────────────────
MINUTA = """
<div class="minuta-section">
  <div class="minuta-header">
    <h2>MINUTA DE REUNIÓN — PIBot</h2>
    <p>Fecha: 5 de mayo de 2026 &nbsp;|&nbsp; Consultas a corregir, tabla de tipos actualizada y pruebas unitarias</p>
  </div>
  <div class="minuta-body">

    <h3>Consultas a corregir</h3>

    <div class="bug-card">
      <div class="bc-q">Q: cual fué el primer imacec</div>
      <div class="bc-r">En febrero de 2026, la serie se reporta con frecuencia mensual.
El IMACEC registró una variación de -0,3% respecto al mismo período del año anterior.
Fuente: BDE</div>
      <div class="bc-p">⚠ PROBLEMA: La pregunta pide el primer valor histórico disponible, pero el bot responde con el dato más reciente (febrero 2026).</div>
    </div>

    <div class="bug-card">
      <div class="bc-q">Q: cuál es el valor del imacec más antiguo</div>
      <div class="bc-r">En febrero de 2026, la serie se reporta con frecuencia mensual.
El IMACEC registró una variación de -0,3% respecto al mismo período del año anterior.
Fuente: BDE</div>
      <div class="bc-p">⚠ PROBLEMA: Igual al anterior — responde el más reciente en lugar del más antiguo.</div>
    </div>

    <div class="bug-card">
      <div class="bc-q">Q: cuál es el valor del imacec historico disponible más antiguo</div>
      <div class="bc-r">En febrero de 2026, el IMACEC es la serie mensual disponible más reciente en el cuadro consultado.
El IMACEC registró una variación de -0,3% respecto al mismo período del año anterior.
Fuente: BDE</div>
      <div class="bc-p">⚠ PROBLEMA: Reconoce que pregunta por "el más antiguo" pero entrega el más reciente.</div>
    </div>

    <div class="bug-card">
      <div class="bc-q">Q: cual fué el primer pib publicado</div>
      <div class="bc-r">En el 4to trimestre de 2025, la serie del PIB se reporta con frecuencia trimestral.
El PIB registró una variación de 1,6% respecto al mismo período del año anterior.
Fuente: BDE</div>
      <div class="bc-p">⚠ PROBLEMA: Responde con el último período disponible, no el primero/más antiguo.</div>
    </div>

    <div class="bug-card">
      <div class="bc-q">Q: cual es la serie del pib de la araucanía desde 1990</div>
      <div class="bc-r">No encontré la serie de PIB solicitada en la Base de Datos Estadística del Banco Central.
Puedes reformular tu pregunta o consultar el catálogo de series disponibles.</div>
      <div class="bc-p">⚠ PROBLEMA: La serie existe (PIB Regional), pero no la encuentra. Falla de mapeo de región o de catálogo.</div>
    </div>

    <div class="bug-card">
      <div class="bc-q">Q: cúal es el pib de la región de la antartica</div>
      <div class="bc-r">En el 4to trimestre de 2025, el PIB de la región de la Antártica se ubicó en 57.246,8 miles de millones de pesos encadenados.
Fuente: BDE</div>
      <div class="bc-p">⚠ PROBLEMA: La "Región de la Antártica Chilena" no existe como unidad del PIB Regional. El bot retorna el agregado nacional en lugar de indicar que no existe esa región.</div>
    </div>

    <div class="obs-card">
      <div class="bc-q">Q: puedo resumírlo en una versión más corta... [follow-up metodológico]</div>
      <div class="bc-r">En el 4º trimestre de 2025, el PIB trimestral mostró una contribución total de 1,6 pp.
Las mayores contribuciones positivas fueron Comercio +0,5 pp, Servicios personales +0,4 pp...
Fuente: BDE</div>
      <div class="bc-p">👁 OBSERVACIÓN: Respuesta de datos, no metodológica. El bot no entendió que era follow-up de contexto metodológico.</div>
    </div>

    <h3>Otros comentarios</h3>
    <ul class="otros-list">
      <li><strong>Sacar recomendaciones de consultas metodológicas:</strong> Las respuestas metodológicas no deben incluir el párrafo de recomendación.</li>
      <li><strong>Follow-up con contexto de período</strong> — Si el usuario pregunta Q1 (ej. "Cuanto pesa la inversión en Chile") y luego Q2 ("dame este valor para el 2020"), el bot no recupera el valor del período solicitado. <em>Caso reportado como: consulta MIXTA / Follow-up fallback.</em></li>
    </ul>

    <h3>Tabla de tipos de consulta (actualizada)</h3>
    <table class="mtable">
      <thead><tr>
        <th style="width:44px">Tipo</th>
        <th>Nombre</th>
        <th>Requisitos</th>
      </tr></thead>
      <tbody>
        <tr><td class="tipo-num">0</td><td><strong>Consultas Metodológicas</strong></td><td>1. El modelo de clasificación responde correctamente<br/>2. <code class="corr">No incluir recomendación</code></td></tr>
        <tr><td class="tipo-num">1</td><td><strong>Contribución Grupal</strong> (aumento o disminuyó)</td><td>1. Señalar en el 1er párrafo si aumentó o disminuyó el PIB/IMACEC<br/>2. Si aumenta → partir por contribuciones positivas; si baja → por negativas<br/>3. 2do párrafo: rankear 3 de mayor y 3 de menor incidencia<br/>4. Formato: <code>Servicios personales -1,1pp</code></td></tr>
        <tr><td class="tipo-num">2</td><td><strong>Variaciones / Valores Desestacionalizados</strong></td><td>1. "desestacionalizado" → <code>calc_mode = prev_period</code> (t-1)<br/>2. PIB: variación trimestral → t-1<br/>3. IMACEC: variación mensual → t-1<br/>4. Evitar redundar con "se publica mensual/trimestral"<br/>5. Eliminar "interanual" si luego se menciona variación<br/>6. Valor desestacionalizado → responder t-1</td></tr>
        <tr><td class="tipo-num">3</td><td><strong>Validación Período Correcto del Indicador</strong></td><td>1. Validar períodos válidos de publicación<br/>2. Agrupar por frecuencia cuando se pida otra frecuencia</td></tr>
        <tr><td class="tipo-num">4</td><td><strong>Crecimiento / PIB Real</strong></td><td>1. "crecimiento último mes" → IMACEC<br/>2. "crecimiento último trimestre" → PIB<br/>3. "actividad que creció más" → PIB</td></tr>
        <tr><td class="tipo-num">5</td><td><strong>Preguntas Fuera del Alcance</strong></td><td>1. Solo contestar sobre PIB e IMACEC<br/>2. Responder: <em>"Esta IA responde consultas del PIB e IMACEC"</em></td></tr>
        <tr><td class="tipo-num">6</td><td><strong>Calendario</strong></td><td>1. Referenciar el link correcto de publicación</td></tr>
        <tr><td class="tipo-num">7</td><td><strong>Contribución Individual</strong></td><td>1. Entregar puntos porcentuales (pp)</td></tr>
        <tr><td class="tipo-num">8</td><td><strong>Actividades No Existentes en el Cuadro</strong></td><td>1. Indicar solo que no existe, sin inventar datos</td></tr>
        <tr><td class="tipo-num">9</td><td><strong>Precios Corrientes / Niveles Nominales</strong></td><td>1. Datos nominales → cuadro precios corrientes<br/>2. "nivel del PIB" → precios corrientes (no encadenado)<br/>3. Datos reales → entregar original + precios corrientes</td></tr>
        <tr><td class="tipo-num">10</td><td><strong>Participaciones</strong></td><td>1. peso / porcentaje / participación → ir a participación y mostrar valor original en formato <code>X,X pp</code> con signo</td></tr>
        <tr><td class="tipo-num">11</td><td><strong>Actividades de Variación Trimestral</strong></td><td>1. Variación trimestral PIB/IMACEC → contribuciones con ajuste estacional t-1<br/>2. "desestacionalizado" → variación período anterior</td></tr>
        <tr><td class="tipo-num">12</td><td><strong>PIB Regional</strong></td><td>1. Responder consultas del PIB regional por región<br/>2. Responder por actividades individuales de la región</td></tr>
        <tr><td class="tipo-num">13</td><td><strong>Consultas de Datos Históricos</strong></td><td>1. Validar el rango de data histórica para PIB e IMACEC</td></tr>
        <tr><td class="tipo-num">14</td><td><strong>Saludos</strong></td><td>1. Responder el saludo</td></tr>
        <tr><td class="tipo-num" style="color:#6366f1">*</td><td><strong>Follow-Up</strong></td><td>Fallback: recuperar contexto de consulta anterior.<br/>Ej: Q1 "Cuanto pesa la inversión en Chile" → Q2 <code class="corr">"dame este valor para el 2020"</code></td></tr>
        <tr><td class="tipo-num" style="color:#6366f1">*</td><td><strong>Consultas Mixtas</strong></td><td>Ej: <code class="corr">"cual es la serie del pib de la araucanía desde 1990"</code><br/>"cuál es la política de revisiones del pib"</td></tr>
      </tbody>
    </table>

    <h3>Pruebas unitarias (PU) por tipo</h3>
    <table class="pu-mtable">
      <thead><tr><th class="pnum">Tipo</th><th>Nombre</th><th>PU completas</th><th>PU mínimas</th></tr></thead>
      <tbody>
        <tr>
          <td class="pnum">0</td><td><strong>Metodológicas</strong></td>
          <td><ul><li>cómo se calcula el pib</li><li>qué es el efecto calendario</li><li>qué es el ajuste estacional</li><li>cuál es la diferencia entre precios corrientes y precios encadenados</li><li>cuáles son los componentes del pib desde el punto de vista del gasto</li><li>por qué razón el pib puede ser negativo</li><li>qué es pp</li><li>puedes explicarme por qué un PIB trimestral puede caer en términos desestacionalizados</li></ul></td>
          <td><ul><li class="min">cómo se calcula el pib</li><li class="min">qué es el ajuste estacional</li><li class="min">cuáles son los componentes del pib del gasto</li></ul></td>
        </tr>
        <tr>
          <td class="pnum">1</td><td><strong>Contribución Grupal</strong></td>
          <td><ul><li>que actividad afecto al aumento del pib el primer trimestre del 2020</li><li>que actividad afecto al aumento del pib el segundo trimestre del 2020</li><li>que actividad afecto a la disminución del pib el segundo trimestre del 2020</li><li>que actividad afecto al aumento del pib</li><li>que actividad afecto a la disminución del pib del cuarto trimestre del 2020</li><li>que actividad afecto al aumento del imacec</li><li>que actividad afecto al aumento del imacec en diciembre del 2025</li></ul></td>
          <td><ul><li class="min">que actividad afecto al aumento del pib el primer trimestre del 2020</li><li class="min">que actividad afecto al aumento del imacec</li><li class="min">cuanto contribuyo la demanda interna al pib</li></ul></td>
        </tr>
        <tr>
          <td class="pnum">2</td><td><strong>Variaciones / Desest.</strong></td>
          <td><ul><li>cual es la variación trimestral del PIB</li><li>cual es la variación mensual del imacec</li><li>cual es la variación del pib con respecto al periodo anterior</li><li>cual es la variación del imacec con respecto al periodo anterior</li><li>Cual es el valor desestacionalizado del IMACEC</li><li>Cual es el valor desestacionalizado del PIB</li><li>cual es la variación trimestral del PIB del primer trimestre 2022</li><li>cual es la variación mensual del imacec de marzo del 2024</li><li>cuales son las variaciones trimestrales del pib el 2021</li><li>Cuales son los valores desestacionalizado del IMACEC desde enero a junio del 2024</li></ul></td>
          <td><ul><li class="min">cual es la variación trimestral del PIB</li><li class="min">Cual es el valor desestacionalizado del IMACEC</li></ul></td>
        </tr>
        <tr>
          <td class="pnum">3</td><td><strong>Validación Período</strong></td>
          <td><ul><li>Cuál fué el imacec de Marzo</li><li>Cual es el pib 2026</li><li>Cual es el imacec de Julio de este año</li><li>cual es el pib de mayo del 2026</li></ul></td>
          <td><ul><li class="min">Cuál fué el imacec de Marzo</li><li class="min">cual es el pib de mayo del 2026</li><li class="min">cual es el imacec del ultimo mes</li><li class="min">cual es el valor del pib del ultimo trimestre</li><li class="min">cual es el pib del primer trimestre del 2023</li><li class="min">cual es el valor del pib del 2023</li></ul></td>
        </tr>
        <tr>
          <td class="pnum">4</td><td><strong>Crecimiento / PIB Real</strong></td>
          <td><ul><li>Cual es el pib de los dos ultimos años</li><li>Cual es el pib real de los dos últimos años</li><li>cuales son los valores del pib real entre 2022 y 2024</li><li>cual es el imacec real del ultimo mes</li><li>cuanto creció la economía el último mes</li><li>cuanto creció la economia en los dos ultimos años</li><li>cuanto creció la economia en los ultimos 5 años</li><li>cuanto crecio la economia el ultimo trimestre</li><li>cuanto creció la economia en los dos ultimos meses</li><li>cuanto creció la economia en los ultimos 6 meses</li></ul></td>
          <td><ul><li class="min">cuanto creció la economia en los dos ultimos meses</li><li class="min">Cual es el pib real de los dos últimos años</li><li class="min">cuanto creció la economia en los ultimos 5 años</li></ul></td>
        </tr>
        <tr>
          <td class="pnum">5</td><td><strong>Fuera del Alcance</strong></td>
          <td><ul><li>quien es la presidenta del banco central</li><li>cual es el valor del dolar observado</li><li>Quienes son los consejeros del banco central</li><li>Cual es el valor de tipos de cambio nominal</li><li>Cual es el valor de las paridades</li><li>Cuales son las divisiones del banco central</li><li>Quien es Hernán Fernandez</li></ul></td>
          <td><ul><li class="min">quien es la presidenta del banco central</li><li class="min">Cual es el valor del dolar observado</li><li class="min">Cual es el valor de tipos de cambio nominal</li></ul></td>
        </tr>
        <tr>
          <td class="pnum">6</td><td><strong>Calendario</strong></td>
          <td><ul><li>cual es la próxima fecha de publicación del IMACEC</li><li>Cuando se publica el próximo PIB</li><li>Cual es el calendario de publicaciones del PIB</li><li>Cual es el calendario de publicaciones del IMACEC</li><li>cuando se publica el próximo pib regional</li></ul></td>
          <td><ul><li class="min">cual es la próxima fecha de publicación del IMACEC</li><li class="min">cuando se publica el próximo pib regional</li></ul></td>
        </tr>
        <tr>
          <td class="pnum">7</td><td><strong>Contribución Individual</strong></td>
          <td><ul><li>cuanto contribuyo la producción de bienes al imacec</li></ul></td>
          <td><ul><li class="min">cuanto contribuyo la producción de bienes al imacec</li></ul></td>
        </tr>
        <tr>
          <td class="pnum">8</td><td><strong>Actividades No Existentes</strong></td>
          <td><ul><li>cuanto contribuyo la producción de bienes al pib</li><li>cuanto contribuyo el turismo al pib</li><li>cuanto contribuyo la pesca al pib</li><li>¿Qué actividad creció más al último trimestre?</li></ul></td>
          <td><ul><li class="min">cuanto contribuyo la producción de bienes al pib</li><li class="min">cuanto contribuyo la pesca al pib</li><li class="min">¿Qué actividad creció más al último trimestre?</li></ul></td>
        </tr>
        <tr>
          <td class="pnum">9</td><td><strong>Precios Corrientes / Niveles</strong></td>
          <td><ul><li>cuanto fueron las exportaciones nominales en el último trimestre</li><li>cuanto fueron las exportaciones nominales en el último año</li><li>cuanto fueron las exportaciones nominales el 2022</li><li>Cuanto fue el consumo nominal en el último trimestre</li><li>Cuanto fue el consumo de hogares nominal en el último trimestre</li><li>Cual es el nivel del PIB</li><li>Cual es el nivel del PIB en el segundo trimestre del 2024</li><li>Cual es el nivel del PIB el 2025</li></ul></td>
          <td><ul><li class="min">cuanto fueron las exportaciones nominales en el último trimestre</li><li class="min">Cual es el nivel del PIB en el segundo trimestre del 2024</li><li class="min">Cuanto fue el consumo de hogares nominal en el último trimestre</li></ul></td>
        </tr>
        <tr>
          <td class="pnum">10</td><td><strong>Participaciones</strong></td>
          <td><ul><li>Cuanto pesa el consumo en el pib</li><li>Cuanto pesa el consumo en el pib el 2018</li><li>Cuanto pesa la inversión en Chile</li><li>Que porcentaje del PIB son las exportaciones</li><li>Que porcentaje del PIB son las exportaciones el 2019</li><li>Cual es la participación de la inversión en Chile</li></ul></td>
          <td><ul><li class="min">Cuanto pesa el consumo en el pib</li><li class="min">Cuanto pesa la inversión en Chile</li></ul></td>
        </tr>
        <tr>
          <td class="pnum">11</td><td><strong>Actividades Variación Trimestral</strong></td>
          <td><ul><li>que actividades incidieron en la variación trimestral del pib/imacec</li><li>imacec desestacionalizada</li><li>contribucion trimestre/trimestre desestacionalizado</li></ul></td>
          <td><ul><li><em>(sin PU mínima definida aún)</em></li></ul></td>
        </tr>
        <tr>
          <td class="pnum">12</td><td><strong>PIB Regional</strong></td>
          <td><ul><li>que actividad afecto al aumento del pib en la región del bío bío</li><li>cual fue la región que menos creció el año 2025</li><li>que región ha tenido el crecimiento más alto del pib en el último año</li><li>que región ha tenido el crecimiento más alto del pib en el último trimestre</li><li>cúal es el pib de la región del bío bío del último trimestre</li><li>cual es el pib de la región de los ríos del segundo trimestre del 2022</li><li>cual es el pib de la región del los lagos 2022</li></ul></td>
          <td><ul><li class="min">que región ha tenido el crecimiento más alto del pib en el último año</li><li class="min">cual fue la región que menos creció el año 2025</li><li class="min">cual es el pib de la región de Santiago</li><li class="min corr">cúal es el pib de la región de la antártica</li><li class="min corr">cúal es el pib de la región de la antartica</li></ul></td>
        </tr>
        <tr>
          <td class="pnum">13</td><td><strong>Datos Históricos</strong></td>
          <td><ul><li>desde cuando hay datos disponibles del pib en la serie histórica</li><li class="corr">cual fué el primer pib publicado</li><li class="corr">cuál es el valor del imacec histórico disponible más antiguo</li><li class="corr">cuál es el valor del imacec más antiguo</li><li class="corr">cual fué el primer imacec</li><li>cual es el pib de chile desde 1900 en adelante</li><li>cual es el valor del pib de 1961</li><li>cual es el valor del pib de 1961 a 1970</li><li>cual es el valor del pib de 1960 en adelante</li><li>cual es el valor del imacec de 1986 en adelante</li><li>entregame los valores del imacec de 1997</li></ul></td>
          <td><ul><li class="min">cual es el pib de chile desde 1900 en adelante</li><li class="min">cual es el valor del pib de 1961 a 1970</li><li class="min">entregame los valores del imacec de 1997</li></ul></td>
        </tr>
        <tr>
          <td class="pnum">14</td><td><strong>Saludos</strong></td>
          <td><ul><li>Hola Me llamo Hernan</li></ul></td>
          <td><ul><li class="min">Hola</li></ul></td>
        </tr>
        <tr>
          <td class="pnum" style="color:#6366f1">*</td><td><strong>Follow-Up (fallback)</strong></td>
          <td><ul><li>Q1: Cuanto pesa la inversión en Chile</li><li class="corr">Q2: dame este valor para el 2020</li></ul></td>
          <td><ul><li class="min corr">Q2 luego de Q1 de participación con período explícito</li></ul></td>
        </tr>
        <tr>
          <td class="pnum" style="color:#6366f1">*</td><td><strong>Consultas Mixtas</strong></td>
          <td><ul><li class="corr">cual es la serie del pib de la región de la araucanía desde 1990</li><li class="corr">cual es la serie del pib de la araucanía desde 1990</li><li>cuál es la política de revisiones del pib</li></ul></td>
          <td><ul><li class="min corr">cual es la serie del pib de la araucanía desde 1990</li></ul></td>
        </tr>
      </tbody>
    </table>

  </div>
</div>
"""

# ── Ensamblado final ──────────────────────────────────────────────────────────
LEYENDA = """
<div class="arch-box">
  <h2>Leyenda de bloques de código</h2>
  <p style="line-height:2.2; font-size:13px">
    <code style="background:#0f172a;color:#f472b6;padding:2px 7px">IF / THEN</code> palabras clave &nbsp;
    <code style="background:#0f172a;color:#93c5fd;padding:2px 7px">condición</code> valor del clasificador &nbsp;
    <code style="background:#0f172a;color:#4ade80;padding:2px 7px">→ acción</code> mutación ResolvedEntities &nbsp;
    <code style="background:#0f172a;color:#fbbf24;padding:2px 7px">REGEX_NAME</code> patrón compilado &nbsp;
    <code style="background:#0f172a;color:#f87171;font-weight:bold;padding:2px 7px">⚠ BUG</code> &nbsp;
    <code style="background:#1e1b4b;color:#a5b4fc;padding:2px 7px">fn()</code> función response.py &nbsp;
    <code style="background:#1e1b4b;color:#6ee7b7;padding:2px 7px">→ inyecta</code> mensaje sistema añadido &nbsp;
    <code style="background:#1e293b;color:#4ade80;font-weight:bold;padding:2px 7px">✓ correcto</code>
    <code style="background:#1e293b;color:#f87171;font-weight:bold;padding:2px 7px">⚠ sesgo</code>
  </p>
</div>
"""

HTML = f"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Análisis de Tipos de Consulta — PIBot v3 (Reglas + LLM + Log)</title>
  <style>{CSS}</style>
</head>
<body>
<header>
  <h1>Análisis de Tipos de Consulta — PIBot &nbsp;<span style="font-weight:300;font-size:15px">v3 · Reglas + LLM + Clasificación Real</span></h1>
  <p>4 de mayo de 2026 &nbsp;|&nbsp; Log fuente: <code style="color:#aad4ff">run_detail_20260504.log</code> &nbsp;|&nbsp;
     Rama: <code style="color:#aad4ff">feature/azc</code> &nbsp;|&nbsp;
     Archivos: <code style="color:#aad4ff">rules/post_classifier.py</code> · <code style="color:#aad4ff">orchestrator/data/response.py</code></p>
</header>
<main>
{MINUTA}
{LEYENDA}
{T0}
{T1}
{T2}
{T3}
{T4}
{T5}
{T6}
{T7}
{T8}
{T9}
{T10}
{T11}
{T12}
{T13}
{T14}
{RESUMEN}
</main>
</body>
</html>
<!-- Contains AI-generated edits. -->
"""

out = Path(__file__).parent / "analisis_tipos_consulta_v3.html"
out.write_text(HTML, encoding="utf-8")
print(f"✓ Generado: {out}  ({len(HTML):,} bytes)")
