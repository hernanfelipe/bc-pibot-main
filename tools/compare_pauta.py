"""Compara las respuestas E2E con el fixture de la pauta: tipo de cálculo, frecuencia y unidad.

Herramienta de QA (no es código del producto): lee la unidad y la frecuencia del texto de la respuesta.
Uso: python3 compare_pauta.py <fixture.json> <pauta_e2e.json> <out.md>
"""
import json
import sys
import unicodedata

MESES = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre",
         "noviembre", "diciembre")


def plain(t):
    t = unicodedata.normalize("NFKD", str(t or "").lower())
    return "".join(c for c in t if not unicodedata.combining(c))


def first_pos(text, markers):
    pos = [text.find(m) for m in markers if text.find(m) >= 0]
    return min(pos) if pos else None


def detect_tipo(text):
    t = plain(text.split("fuente:")[0])
    cands = {
        "contribucion": first_pos(t, (" pp", "pp,", "pp.", "pp;", "pp*", " puntos porcentuales")),
        "participacion": first_pos(t, ("% del pib", "en terminos del pib", "participacion de", "represento")),
        "nivel": first_pos(t, ("miles de millones", " usd", "dolares")),
        "variacion_periodo": first_pos(t, ("respecto al periodo anterior", "respecto del periodo anterior")),
        "variacion_anual": first_pos(t, ("mismo periodo del ano anterior", "igual periodo del ano anterior",
                                         "respecto al mismo mes", "respecto al ano anterior", "crecio", "variacion anual", "en terminos anuales")),
    }
    found = {k: v for k, v in cands.items() if v is not None}
    if not found:
        return None, set()
    return min(found, key=found.get), set(found)


def detect_freq(text):
    t = plain(text.split("fuente:")[0])[:160]
    pos = {"M": first_pos(t, tuple(m + " " for m in MESES)), "T": first_pos(t, ("trimestre", "-q")),}
    found = {k: v for k, v in pos.items() if v is not None}
    if found:
        return min(found, key=found.get)
    return "A" if any(ch.isdigit() for ch in t) else None


def main(fix_path, res_path, out_path):
    fixture = {r["n"]: r for r in json.load(open(fix_path, encoding="utf-8"))}
    results = {int(r["n"]): r for r in json.load(open(res_path, encoding="utf-8"))}
    lines, total, ok_tipo, ok_freq, diffs = [], 0, 0, 0, []
    lines.append("| # | Pregunta | Tipo esperado | Tipo obtenido | Frec. esp. | Frec. obt. | Unidad esp. | Resultado |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for n in sorted(fixture):
        f = fixture[n]
        r = results.get(n) or {}
        text = r.get("texto") or ""
        if f["ruta"] != "datos" or not f["tipo_calculo"]:
            lines.append(f"| {n} | {f['pregunta'][:60]} | {f['ruta']} | — | — | — | — | (no aplica) |")
            continue
        total += 1
        primary, present = detect_tipo(text)
        freq = detect_freq(text)
        exp = f["tipo_calculo"]
        # Contribución: la respuesta abre con la variación del total y luego las pp → basta que estén las pp.
        tipo_ok = primary == exp or (exp == "contribucion" and "contribucion" in present) \
            or (exp == "variacion_anual" and primary is None and "%" in text)
        freq_ok = (freq == f["frecuencia"]) or f["frecuencia"] is None
        ok_tipo += tipo_ok
        ok_freq += freq_ok
        mark = "OK" if tipo_ok and freq_ok else ("revisar" if f.get("revisar") else "DIF")
        if mark != "OK":
            diffs.append((n, f["pregunta"], exp, primary, f["frecuencia"], freq, text[:220].replace("\n", " "),
                          f.get("revisar")))
        lines.append(f"| {n} | {f['pregunta'][:60]} | {exp} | {primary} | {f['frecuencia']} | {freq} | {f['unidad']} | {mark} |")
    head = [f"Filas de datos evaluadas: {total}", f"Tipo de cálculo/unidad OK: {ok_tipo}/{total}",
            f"Frecuencia OK: {ok_freq}/{total}", ""]
    det = ["", "### Diferencias", ""]
    for n, q, exp, got, fe, fo, txt, rev in diffs:
        det.append(f"- **{n}** {q} — esperado {exp}/{fe}, obtenido {got}/{fo}{' (fila marcada revisar: ' + rev + ')' if rev else ''}")
        det.append(f"  > {txt}")
    open(out_path, "w", encoding="utf-8").write("\n".join(head + lines + det) + "\n")
    print("\n".join(head))
    for d in diffs:
        print("DIF" if not d[7] else "REV", d[0], d[1][:60], "| esp", d[2], d[4], "| obt", d[3], d[5], "|", d[6][:150])


if __name__ == "__main__":
    main(*sys.argv[1:4])
