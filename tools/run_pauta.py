"""Corre preguntas de la pauta QA v3 (sesión nueva por pregunta) e imprime ruta, gráfico y texto.

Uso: python3 tools/run_pauta.py <base> <out.json> "N|pregunta" ...
Luego: python3 tools/compare_pauta.py tests/fixtures/pauta_qa_v3_expected.json <out.json> <reporte.md>
(PLAN_MEDIDA_PAUTA §4.4)."""
import json, sys, urllib.request, uuid
BASE, OUT = sys.argv[1].rstrip("/"), sys.argv[2]
def req(method, path, body=None, stream=False):
    r = urllib.request.Request(BASE + path, data=json.dumps(body).encode() if body is not None else None, method=method,
                               headers={"Content-Type": "application/json"})
    resp = urllib.request.urlopen(r, timeout=240)
    return resp if stream else json.loads(resp.read().decode())
results = []
for item in sys.argv[3:]:
    n, q = item.split("|", 1)
    text, s, charts, src = "", {}, [], None
    for raw in req("POST", "/api/admin/debug/chat", {"message": q, "session_id": f"qa-{uuid.uuid4().hex[:6]}", "conversation_history": []}, stream=True):
        line = raw.decode("utf-8", "ignore").strip()
        if not line.startswith("data:"): continue
        ev = json.loads(line[5:])
        t = ev.get("type")
        if t == "chunk": text += ev.get("content", "")
        elif t == "chart":
            sp = ev.get("spec") or {}
            charts.append({"tipo": (sp.get("chart") or {}).get("type"), "freq": sp.get("frequency"), "metric": sp.get("metric"),
                           "series": len(sp.get("series") or []), "rango": [sp.get("period_start"), sp.get("period_end")]})
        elif t == "sources": src = [c["docname"] for c in ev.get("citas") or []]
        elif t == "debug_summary": s = ev
    route = ((s.get("hybrid") or {}).get("route") or {})
    res = {"n": n, "pregunta": q, "ruta": f"{route.get('decision')}/{route.get('sub')}", "regla": route.get("rule"),
           "graficos": charts, "fuentes": src, "ms": s.get("total_ms"), "texto": text}
    results.append(res)
    clean = " ".join(text.replace("##CSV_DOWNLOAD_START", "[CSV ").split())
    print(f"[{n}] {q}\n  ruta={res['ruta']} regla={res['regla']} ms={res['ms']} graf={charts} fuentes={src}\n  {clean[:520]}\n")
json.dump(results, open(OUT, "w"), ensure_ascii=False, indent=1)
