"""Valida que todas las series del catálogo existan en la API BDE (SearchSeries).

Usa 4 solicitudes (una por frecuencia: diaria, mensual, trimestral, anual), no una por serie.
Para cada código inexistente sugiere el de igual tipo que sí existe (p. ej. precios corrientes
desestacionalizados usan ``.EP18.1.T``, no ``.EP18.3.T``).

Uso:  python tools/validate_catalog_bde.py [ruta_catalogo]
Sale con código 1 si hay series inexistentes. Credenciales: BDE_USER/BDE_PASS o las del panel /sync.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

BASE = os.getenv("BDE_BASE_URL", "https://si3.bcentral.cl/SieteRestWS/SieteRestWS.ashx")
FREQS = ("DAILY", "MONTHLY", "QUARTERLY", "ANNUAL")


def _credentials() -> tuple[str, str]:
    try:
        from backend.admin_sync import _read_bde_file

        data = _read_bde_file()
        if data:
            return data["user"], data["pass"]
    except Exception:  # noqa: BLE001
        pass
    return os.getenv("BDE_USER", ""), os.getenv("BDE_PASS", "")


def api_series() -> dict:
    user, pwd = _credentials()
    out: dict = {}
    for freq in FREQS:
        resp = requests.get(BASE, params={"user": user, "pass": pwd, "function": "SearchSeries", "frequency": freq},
                            timeout=120)
        data = resp.json()
        if data.get("Codigo") != 0:
            raise SystemExit(f"SearchSeries {freq}: Codigo {data.get('Codigo')} {data.get('Descripcion')}")
        for item in data.get("SeriesInfos") or []:
            out[item["seriesId"]] = item
    return out


def suggest(sid: str, api: dict) -> str | None:
    """Mismo código con otro sufijo de ajuste (.0/.1/.3) que sí exista en la API."""
    m = re.match(r"^(.*\.)(\d)(\.[A-Z])$", sid)
    if not m:
        return None
    for alt in ("0", "1", "3"):
        cand = f"{m.group(1)}{alt}{m.group(3)}"
        if cand != sid and cand in api:
            return cand
    return None


def main() -> int:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "orchestrator" / "catalog" / "catalog.json"
    catalog = json.loads(path.read_text(encoding="utf-8"))
    api = api_series()
    total, missing = 0, []
    for cuadro, data in catalog.items():
        for s in data.get("series", []):
            total += 1
            if s["id"] not in api:
                missing.append((cuadro, s["id"], s.get("short_title")))
    print(f"Series en catálogo: {total} | en la API: {total - len(missing)} | inexistentes: {len(missing)}")
    for cuadro, sid, title in missing:
        alt = suggest(sid, api)
        hint = f" → sugerida {alt} ({api[alt]['spanishTitle'][:80]})" if alt else " → sin equivalente directo"
        print(f"  - {sid} ({title}) en «{cuadro[:70]}»{hint}")
    return 1 if missing else 0


if __name__ == "__main__":
    raise SystemExit(main())
