"""Nodo ``hybrid``: rutas nuevas del clasificador de intención híbrido.

Sólo se alcanza con el clasificador híbrido activo (``route_decision == "hybrid"``). Reutiliza el
nodo de datos existente (se le pasa una copia del estado con la clasificación de cada serie) y el
retriever del nodo RAG; no duplica la lógica de datos.

Sub-rutas (``state["hybrid"]["route"]["sub"]``):
- ``data_multi``: una pasada del nodo de datos por serie, en secuencia (cada una con su cuadro).
- ``data_rag``  : recuperación metodológica EN PARALELO con la preparación de datos; el LLM de
                  datos redacta una sola respuesta con ambos contextos.
- ``analysis``  : LLM sin tool calls con cifras preparadas en código; más razonamiento.
- ``clarify``   : plan de completar el prompt (pide lo que falta y propone la pregunta completa).
- ``calendar``  : fecha de publicación desde el calendario administrado (JSON), sin LLM.
- ``history``   : historia de publicación (respuesta fija de Rule19 con el concepto del LLM), sin LLM.
- ``projection``: proyecciones/IPoM (respuesta fija de Rule22), sin LLM.

Multiserie consolidada: la preparación de cada serie (entidades → reglas → búsqueda → filtro) corre en
paralelo y SIN LLM; los cuadros se fusionan en un solo payload y el LLM de datos redacta UNA respuesta
(puede pedir varias tools en la misma vuelta). Respaldo: pasadas secuenciales por serie.
"""
from __future__ import annotations

import copy
import json
import logging
from pathlib import Path
import os
import time
from concurrent.futures import Future, ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional

from langgraph.types import StreamWriter

from orchestrator import runtime as debug_timing
from orchestrator.classifier.hybrid import HybridResult
from orchestrator.classifier.hybrid import classification_for_series, series_label

from ..state import AgentState, _emit_stream_chunk, _emit_ui_event

logger = logging.getLogger(__name__)

_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="hybrid")


# ---------------------------------------------------------------------------
# Contexto metodológico (RAG) para data_rag
# ---------------------------------------------------------------------------

def retrieve_rag_context(retriever: Any, question: str, normalized: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Recupera fragmentos metodológicos con el mismo retriever y límites del nodo RAG.

    Devuelve {context, sources, sufficient}. Nunca lanza excepción.
    """
    out: Dict[str, Any] = {"context": "", "sources": [], "sufficient": False}
    if retriever is None:
        return out
    try:
        from orchestrator.llm.llm_adapter import (
            _collect_doc_references, _first_entity_value, _rag_min_context_chars, _rag_min_docs,
        )

        indicator = _first_entity_value((normalized or {}).get("indicator")).lower()
        qlow = (question or "").lower()
        topic = "pib" if ("pib" in indicator or "pib" in qlow) else ("imacec" if ("imacec" in indicator or "imacec" in qlow) else None)
        payload: Dict[str, Any] = {"query": question}
        if topic:
            payload["filter"] = {"topic": topic}
        try:
            docs = retriever.invoke(payload)
        except Exception:  # noqa: BLE001
            docs = retriever.invoke(question)
        docs = list(docs or [])
        max_chars = int(os.getenv("RAG_CONTEXT_MAX_CHARS", "8000"))
        chunks: List[str] = []
        used = 0
        for d in docs:
            page = getattr(d, "page_content", "") or ""
            if not page or used >= max_chars:
                continue
            snippet = page[: max_chars - used]
            chunks.append(snippet)
            used += len(snippet)
        context = "\n\n".join(chunks)
        out.update({
            "context": context,
            "sources": _collect_doc_references(docs, max_items=3) if docs else [],
            "docs": docs,
            "sufficient": len(docs) >= _rag_min_docs() and len(context) >= _rag_min_context_chars(),
        })
    except Exception:  # noqa: BLE001
        logger.warning("[HYBRID] recuperación RAG falló", exc_info=True)
    return out


def rag_extra_system(rag: Dict[str, Any]) -> str:
    """Mensaje de sistema que se agrega al LLM de datos en una consulta mixta."""
    if not rag.get("context") or not rag.get("sufficient"):
        return (
            "La consulta también pregunta por metodología, pero no se encontró documentación metodológica "
            "suficiente. Responde primero el dato con las reglas habituales y luego indica en una línea que no "
            "encontraste documentación metodológica suficiente para esa parte. No inventes metodología."
        )
    return (
        "CONSULTA MIXTA (datos + metodología). Primero responde el dato con las reglas habituales (las cifras "
        "sólo pueden salir de las tools). Luego agrega un párrafo que comience con 'Cómo se calcula:' y explica "
        "la metodología usando EXCLUSIVAMENTE el siguiente contexto. Si el contexto no cubre lo preguntado, "
        "dilo y no inventes.\n\nCONTEXTO METODOLÓGICO (RAG):\n" + str(rag["context"])
    )


def _methodology_footer(rag: Dict[str, Any], question: str) -> str:
    if not rag.get("sources"):
        return ""
    try:
        from .llm import _build_methodology_footer

        adapter = SimpleNamespace(get_last_rag_sources=lambda: list(rag["sources"]))
        return _build_methodology_footer(adapter, question, max_sources=int(os.getenv("RAG_FOOTER_MAX_SOURCES", "2")))
    except Exception:  # noqa: BLE001
        return ""


# ---------------------------------------------------------------------------
# Estado por serie para reutilizar el nodo de datos
# ---------------------------------------------------------------------------

def state_for_series(state: AgentState, series: Optional[Dict[str, Any]], *, force_plot: bool = False,
                     reuse_workspace: bool = False, extra: Any = None) -> Dict[str, Any]:
    """Copia superficial del estado con la clasificación de UNA serie (o la de BERT si ``series`` es None)."""
    sub: Dict[str, Any] = dict(state)
    if series is not None:
        sub["classification"] = classification_for_series(state.get("question", ""), series, state.get("classification"))
        sub["entities"] = []
    context = dict(state.get("context") or {})
    context["reuse_workspace"] = bool(reuse_workspace)
    sub["context"] = context
    hybrid = dict(state.get("hybrid") or {})
    hybrid["force_plot"] = bool(force_plot)
    sub["hybrid"] = hybrid
    if extra is not None:
        sub["_hybrid_extra"] = extra   # str o Future[str]; lo resuelve data_node al armar el payload
    return sub


def section_extra(labels: List[str], idx: int, inner: Any = None) -> Callable[[], str]:
    """Instrucción de sección para multiserie (+ contexto extra opcional, p. ej. RAG en la última).

    Cada pasada del nodo de datos recibe la pregunta original completa; sin esta instrucción el LLM
    de una sección comentaba también las otras series usando el cuadro equivocado.
    """
    others = [label for i, label in enumerate(labels) if i != idx]

    def build() -> str:
        text = (
            f"RESPUESTA POR SECCIONES: esta sección responde SÓLO sobre «{labels[idx]}». "
            + (f"Las series {', '.join('«' + o + '»' for o in others)} se responden en otras secciones con sus "
               "propios cuadros: NO las menciones ni digas que no están disponibles. " if others else "")
            + "No repitas un encabezado con el nombre de la serie."
        )
        if inner is not None:
            more = inner() if callable(inner) else str(inner)
            if more:
                text += "\n\n" + more
        return text

    return build


def run_series_sequence(
    data_node: Callable[..., Dict[str, Any]],
    state: AgentState,
    series_list: List[Dict[str, Any]],
    writer: Optional[StreamWriter],
    *,
    force_plot: bool = False,
    last_extra: Any = None,
) -> Dict[str, Any]:
    """Ejecuta el nodo de datos una vez por serie, en secuencia, con un encabezado por sección."""
    outputs: List[str] = []
    last: Dict[str, Any] = {}
    workspaces: List[Dict[str, Any]] = []
    labels = [series_label(s) for s in series_list]
    for idx, series in enumerate(series_list):
        header = ("\n\n" if idx else "") + f"**{labels[idx]}**\n\n"
        _emit_stream_chunk(header, writer)
        extra = section_extra(labels, idx, last_extra if idx == len(series_list) - 1 else None)
        t0 = time.perf_counter()
        sub_state = state_for_series(state, series, force_plot=force_plot, extra=extra)
        if len(series_list) > 1:
            # El alcance también va en la pregunta (más visible para el LLM que un mensaje de sistema).
            sub_state["question"] = f"{state.get('question', '')} (En esta parte responde sólo sobre {labels[idx]}.)"
        with debug_timing.phase(f"hybrid.data_multi.{idx + 1}"):
            result = data_node(sub_state, writer=writer) or {}
        logger.info("[HYBRID] data_multi serie %d/%d %s (%.0f ms)", idx + 1, len(series_list),
                    series_label(series), (time.perf_counter() - t0) * 1000.0)
        outputs.append(header + str(result.get("output") or ""))
        if isinstance(result.get("workspace"), dict):
            workspaces.append(result["workspace"])
        last = result
    merged = dict(last)
    merged["output"] = "".join(outputs)
    if workspaces:
        ws = dict(workspaces[-1])
        ws["multi_series"] = [
            {k: w.get(k) for k in ("cuadro_file", "cuadro_name", "indicator", "frequency", "series_ids")}
            for w in workspaces
        ]
        merged["workspace"] = ws
    return merged


# ---------------------------------------------------------------------------
# Multiserie consolidada (una sola redacción)
# ---------------------------------------------------------------------------

_MAX_CONSOLIDATED = 4
_FREQ_CODE = {"m": "M", "mensual": "M", "q": "T", "t": "T", "trimestral": "T", "a": "A", "anual": "A"}


def _fill_from_workspace(series: Dict[str, Any], workspace: Dict[str, Any]) -> Dict[str, Any]:
    """Una serie 'de la sesión' toma indicador y frecuencia del workspace si el LLM no los trae."""
    if not series.get("referencia_sesion") or not workspace:
        return series
    out = dict(series)
    if not out.get("indicador") and workspace.get("indicator"):
        out["indicador"] = str(workspace["indicator"])
    if not out.get("frecuencia") and workspace.get("frequency"):
        out["frecuencia"] = _FREQ_CODE.get(str(workspace["frequency"]).strip().lower())
    return out


def prepare_series(state: AgentState, series: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Entidades → reglas → búsqueda del cuadro → filtro, sin LLM. None si no hay cuadro."""
    from . import data as data_mod

    try:
        sub = state_for_series(state, series)
        _q, _entities, ent = data_mod._extract_entities_from_state(sub)
        data_mod.apply_business_rules(ent)
        matches = data_mod.search_output_payloads(str(data_mod._DATA_STORE_DIR), **data_mod._build_search_kwargs(ent))
        if not matches:
            return None
        obs = data_mod._filter_series_by_entities(matches[0]["payload"], ent)
        return {"series": series, "label": series_label(series), "match": matches[0], "obs": obs}
    except Exception:  # noqa: BLE001
        logger.warning("[HYBRID] no se pudo preparar la serie %s", series, exc_info=True)
        return None


def merge_prepared(prepared: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Un solo payload con las series de todos los cuadros, cada una etiquetada con su cuadro y fuente."""
    primary = prepared[0]
    merged: Dict[str, Any] = dict(primary["obs"])
    series_out: List[Dict[str, Any]] = []
    seen = set()
    sources: List[Dict[str, Any]] = []
    for item in prepared:
        obs = item["obs"]
        ids = []
        for s in obs.get("series") or []:
            sid = s.get("series_id")
            if sid in seen:
                continue
            seen.add(sid)
            tagged = dict(s)
            tagged["cuadro_name"] = obs.get("cuadro_name")
            tagged["source_url"] = obs.get("source_url")
            tagged["_cuadro_file"] = Path(str(item["match"].get("file_path") or "")).name
            series_out.append(tagged)
            ids.append(sid)
        sources.append({
            "label": item["label"], "cuadro_name": obs.get("cuadro_name"), "source_url": obs.get("source_url"),
            "frequency": item["match"].get("frequency") or obs.get("frequency"), "series_ids": ids[:4],
            "cuadro_file": str(item["match"].get("file_path") or ""),
        })
    merged["series"] = series_out
    merged["_multi_sources"] = sources
    merged["_primary_file"] = str(primary["match"].get("file_path") or "")
    merged["cuadro_name"] = " + ".join(str(x["cuadro_name"]) for x in sources if x.get("cuadro_name"))
    return merged


def multi_instruction(merged: Dict[str, Any], missing: List[str]) -> str:
    lines = []
    for src in merged.get("_multi_sources") or []:
        lines.append(f"- {src['label']}: cuadro «{src.get('cuadro_name')}», frecuencia {src.get('frequency') or '—'}, "
                     f"series_id principal {', '.join(map(str, src.get('series_ids') or [])) or '—'}")
    text = (
        "CONSULTA DE VARIAS SERIES. La pregunta pide estas series (cada una de su propio cuadro, ya cargadas):\n"
        + "\n".join(lines)
        + "\nConsulta CADA serie con get_series_data o inspect_view usando su series_id y SU frecuencia (puedes "
        "llamar varias tools en la misma vuelta). Redacta UNA sola respuesta integrada y natural: para cada serie "
        "indica su período y su frecuencia correctos (no asumas la misma frecuencia para todas) y compáralas sólo "
        "si tiene sentido. No uses encabezados por serie. No digas que una serie de esta lista no está disponible."
    )
    if missing:
        text += f"\nNo se encontró un cuadro para: {', '.join(missing)}. Indícalo en una frase breve."
    return text


def run_consolidated(
    data_node: Callable[..., Dict[str, Any]],
    state: AgentState,
    series_list: List[Dict[str, Any]],
    writer: Optional[StreamWriter],
    *,
    force_plot: bool = False,
    last_extra: Any = None,
) -> Optional[Dict[str, Any]]:
    """Varias series en UNA llamada al LLM de datos. None si no aplica (se usa el camino secuencial)."""
    if len(series_list) < 2 or len(series_list) > _MAX_CONSOLIDATED:
        return None
    workspace = state.get("workspace") or {}
    series_list = [_fill_from_workspace(s, workspace) for s in series_list]
    t0 = time.perf_counter()
    with debug_timing.phase("hybrid.multi.prepare_parallel"):
        prepared_all = list(_POOL.map(lambda s: prepare_series(state, s), series_list))
    prepared = [p for p in prepared_all if p]
    missing = [series_label(s) for s, p in zip(series_list, prepared_all) if not p]
    logger.info("[HYBRID] multiserie: %d/%d series preparadas en paralelo (%.0f ms)",
                len(prepared), len(series_list), (time.perf_counter() - t0) * 1000.0)
    if len(prepared) < 2:
        return None
    merged = merge_prepared(prepared)

    def extra() -> str:
        text = multi_instruction(merged, missing)
        if last_extra is not None:
            more = last_extra() if callable(last_extra) else str(last_extra)
            if more:
                text += "\n\n" + more
        return text

    sub_state = state_for_series(state, series_list[0], force_plot=force_plot, extra=extra)
    sub_state["_hybrid_observations"] = merged
    with debug_timing.phase("hybrid.multi.data"):
        result = dict(data_node(sub_state, writer=writer) or {})
    if isinstance(result.get("workspace"), dict):
        ws = dict(result["workspace"])
        ws["multi_series"] = [
            {"cuadro_file": src.get("cuadro_file"), "cuadro_name": src.get("cuadro_name"),
             "indicator": src.get("label"), "frequency": src.get("frequency"), "series_ids": src.get("series_ids")}
            for src in merged["_multi_sources"]
        ]
        result["workspace"] = ws
    return result


# ---------------------------------------------------------------------------
# Análisis (LLM sin tools)
# ---------------------------------------------------------------------------

_ANALYSIS_PROMPT = (
    "Eres PIBot, asistente económico del Banco Central de Chile. Haz el análisis estadístico pedido usando "
    "EXCLUSIVAMENTE las cifras oficiales que recibes (series de la Base de Datos Estadísticos del Banco Central). "
    "No inventes cifras ni calcules valores que no puedas derivar directamente de esos registros. "
    "Estructura: 1) conclusión principal en una frase, 2) evidencia con cifras y períodos, 3) matices o "
    "advertencias (series revisables, períodos incompletos). Español de Chile, sin opiniones de política monetaria. "
    "Usa los porcentajes tal como vienen (1 decimal, coma decimal) y redondea los niveles a 1 decimal.\n"
    "PROHIBIDO: mencionar 'bloque', 'DATOS', 'contexto', 'JSON' o cómo recibiste la información, y pedirle datos al "
    "usuario: tú consultas la Base de Datos Estadísticos.\n"
    "COMPARACIONES (varias series): di la frecuencia y la medida usadas (p. ej. 'en variación anual, trimestral'); "
    "compara período a período con la tabla 'comparacion'; si alguna serie se convirtió de frecuencia "
    "('conversion_frecuencia'), menciónalo en una frase (p. ej. 'el IMACEC se muestra trimestral para compararlo "
    "con el PIB'). Si hay 'faltantes', di 'No encontré <serie> en la Base de Datos Estadísticos' y compara sólo "
    "lo disponible, sin inventar. Contribuciones: contribución ≈ peso × variación; el cociente contribución/crecimiento "
    "no es el peso; las tasas de distintos componentes no se restan; sin ponderaciones no hay cálculo exacto (explicita "
    "supuestos); para doce meses se usa la variación interanual. Si el IMACEC trimestral y el PIB coinciden, explica que es esperable: el IMACEC se "
    "concilia con las Cuentas Nacionales trimestrales, por lo que su variación trimestral coincide con la del PIB."
)


def _fmt_pct(value: Any) -> Optional[str]:
    try:
        return f"{float(str(value).replace('%', '')):.1f}%"
    except (TypeError, ValueError):
        return None


def _fmt_record(record: Dict[str, Any]) -> Dict[str, Any]:
    """Registro con porcentajes como texto ya redondeado (convención del proyecto: nunca % numéricos)."""
    out: Dict[str, Any] = {"period": record.get("period")}
    try:
        out["value"] = round(float(record.get("value")), 2)
    except (TypeError, ValueError):
        out["value"] = None
    for key in ("yoy_pct", "pct"):
        raw = record.get(key)
        if raw is None:
            raw = record.get({"yoy_pct": "yoy", "pct": "prev_period"}[key])
        out[key] = _fmt_pct(raw) if raw is not None else None
    return out


def build_analysis_context(observations: Dict[str, Any], series_ids: Optional[List[str]] = None,
                           max_records: int = 36, *, metric: Optional[str] = None,
                           faltantes: Optional[List[str]] = None) -> Dict[str, Any]:
    """Cifras para el análisis.

    Una serie: estadísticas de ``inspect_view`` + últimos registros (como antes).
    Varias series (comparación): misma frecuencia (la más detallada común a todas), misma medida y mismos
    períodos, con una tabla ``comparacion`` período a período (PLAN_AJUSTES_5).
    """
    from orchestrator.data._tools import (
        _find_series, _handle_inspect_view, _ordered_available_frequencies, _series_records,
        common_frequency, ensure_frequency,
    )
    from orchestrator.data.view import DEFAULT_RANGE, METRIC_NAMES

    series_list = observations.get("series") or []
    chosen = [s for s in (_find_series(series_list, sid) for sid in (series_ids or [])) if s] or series_list[:3]
    chosen = chosen[:4]
    multi = len(chosen) >= 2
    common = common_frequency(observations, [str(s.get("series_id")) for s in chosen]) if multi else None
    blocks: List[Dict[str, Any]] = []
    for found in chosen:
        sid = str(found.get("series_id"))
        native = (_ordered_available_frequencies(found) or [None])[0]
        freq = common or native
        if not freq:
            continue
        if freq != native and ensure_frequency(observations, sid, freq):
            found = _find_series(observations.get("series") or [], sid) or found
        stats = json.loads(_handle_inspect_view({"series_ids": [sid], "frequency": freq}, observations))
        records = [_fmt_record(r) for r in _series_records(found, freq)[-max_records:]]
        block = {
            "series_id": sid,
            "titulo": found.get("short_title") or found.get("long_title"),
            "cuadro": found.get("cuadro_name") or observations.get("cuadro_name"),
            "frecuencia": freq,
            "estadisticas": (stats.get("series") or [{}])[0],
            "registros": records,
        }
        if multi and native and freq != native:
            block["conversion_frecuencia"] = f"{native}→{freq}"
        blocks.append(block)
    context: Dict[str, Any] = {"cuadro": observations.get("cuadro_name"), "source_url": observations.get("source_url", ""),
                               "series": blocks}
    if multi and len(blocks) >= 2:
        m = metric if metric in ("yoy_pct", "pct", "value") else "yoy_pct"
        freq = blocks[0]["frecuencia"]
        by_period = [{r["period"]: r.get(m) for r in b["registros"]} for b in blocks]
        common_periods = sorted(set.intersection(*[set(x) for x in by_period]))[-DEFAULT_RANGE.get(freq, 8):]
        context["comparacion"] = {
            "frecuencia": freq,
            "medida": METRIC_NAMES.get(m, m),
            "filas": [{"period": p, **{b["titulo"] or b["series_id"]: by_period[i].get(p) for i, b in enumerate(blocks)}}
                      for p in common_periods],
        }
        context["fuentes"] = [{"serie": b["titulo"], "cuadro": b["cuadro"],
                               "source_url": (_find_series(observations.get("series") or [], b["series_id"]) or {}).get("source_url")
                               or observations.get("source_url", "")} for b in blocks]
    if faltantes:
        context["faltantes"] = list(faltantes)
    return context


def _analysis_observations(state: AgentState, route: Dict[str, Any], series: List[Dict[str, Any]]):
    """(observations, series_ids, faltantes) con TODAS las series de la consulta (PLAN_AJUSTES_5).

    - Series nombradas: ``prepare_series`` en paralelo (reglas → búsqueda → filtro, sin LLM).
    - Series de la sesión (``referencia_sesion``): las del workspace, con su cuadro (vista del gráfico activo).
    - Una sola serie: comportamiento anterior (workspace o primera serie).
    """
    from . import data as data_mod

    ws = state.get("workspace") or {}
    named = [s for s in series if isinstance(s, dict) and not s.get("referencia_sesion")]
    session = [s for s in series if isinstance(s, dict) and s.get("referencia_sesion")]
    use_ws = bool(ws) and (bool(session) or (route.get("reuse_workspace") and not named))
    if len(named) + (1 if use_ws else 0) <= 1:
        if route.get("reuse_workspace"):
            match = data_mod._load_workspace_cuadro(state)
            if match:
                return match["payload"], list(ws.get("series_ids") or []), []
        if named or session:
            item = named[0] if named else _fill_from_workspace(session[0], ws)
            prep = prepare_series(state, item)
            if prep:
                return data_mod._tag_series_cuadro(prep["obs"], prep["match"].get("file_path")), [], []
            return None, [], [series_label(item)]
        sub = state_for_series(state, None)
        _q, _entities, ent = data_mod._extract_entities_from_state(sub)
        data_mod.apply_business_rules(ent)
        matches = data_mod.search_output_payloads(str(data_mod._DATA_STORE_DIR), **data_mod._build_search_kwargs(ent))
        if not matches:
            return None, [], []
        return data_mod._filter_series_by_entities(matches[0]["payload"], ent), [], []

    prepared = list(_POOL.map(lambda it: prepare_series(state, it), named[:_MAX_CONSOLIDATED]))
    faltantes = [series_label(it) for it, p in zip(named, prepared) if not p]
    ok = [p for p in prepared if p]
    ids: List[str] = []
    ws_series: List[Dict[str, Any]] = []
    if use_ws:
        ws_series = data_mod._extra_view_series(ws, [], None)
        ids.extend(str(x.get("series_id")) for x in ws_series[:1])
    if not ok and not ws_series:
        return None, [], faltantes
    merged = merge_prepared(ok) if ok else {"series": [], "cuadro_name": ws_series[0].get("cuadro_name"),
                                           "source_url": ws_series[0].get("source_url")}
    have = {str(x.get("series_id")) for x in merged.get("series") or []}
    merged["series"] = ws_series + [x for x in merged.get("series") or [] if str(x.get("series_id")) not in
                                    {str(w.get("series_id")) for w in ws_series}]
    for p in ok:
        first = next((x for x in (p.get("obs") or {}).get("series") or [] if isinstance(x, dict) and x.get("series_id")), None)
        if first and str(first["series_id"]) not in ids:
            ids.append(str(first["series_id"]))
    del have
    return merged, ids, faltantes


def _stream_analysis(question: str, history: List[Dict[str, str]], context: Dict[str, Any], complejidad: str,
                     writer: Optional[StreamWriter], *, client: Any = None) -> str:
    model = os.getenv("ANALYSIS_MODEL") or os.getenv("OPENAI_MODEL") or "gpt-4.1"
    effort = {"baja": "low", "media": "medium", "alta": "high"}.get(complejidad, "medium")
    messages: List[Dict[str, str]] = [{"role": "system", "content": _ANALYSIS_PROMPT}]
    for turn in [t for t in (history or []) if isinstance(t, dict) and t.get("content")][-6:]:
        if turn.get("role") in ("user", "assistant"):
            messages.append({"role": turn["role"], "content": str(turn["content"])[:1500]})
    messages.append({"role": "system", "content": "CIFRAS OFICIALES:\n" + json.dumps(context, ensure_ascii=False)})
    messages.append({"role": "user", "content": question})
    if client is None:
        from orchestrator.classifier.hybrid import _client

        client = _client()
    try:
        stream = client.chat.completions.create(model=model, messages=messages, stream=True, reasoning_effort=effort)
    except Exception:  # noqa: BLE001 - modelos sin reasoning_effort
        stream = client.chat.completions.create(model=model, messages=messages, stream=True)
    parts: List[str] = []
    for chunk in stream:
        try:
            delta = chunk.choices[0].delta.content
        except (AttributeError, IndexError):
            delta = None
        if delta:
            parts.append(delta)
            _emit_stream_chunk(delta, writer)
    return "".join(parts)


# ---------------------------------------------------------------------------
# Aclaración (plan de completar el prompt)
# ---------------------------------------------------------------------------

_FALTANTE_TXT = {"indicador": "qué indicador (PIB o IMACEC)", "periodo": "qué período", "período": "qué período",
                 "region": "qué región", "región": "qué región", "serie": "qué serie"}


def _plain(text: str) -> str:
    return "".join(ch for ch in (text or "").lower() if ch.isalnum())


def build_clarification(hybrid: HybridResult, question: str = "") -> str:
    faltan = [_FALTANTE_TXT.get(f.strip().lower(), f.strip()) for f in hybrid.faltantes if f.strip()]
    if not faltan:
        faltan = ["qué indicador (PIB o IMACEC) y qué período"]
    texto = "Para responderte con precisión necesito saber " + ", ".join(dict.fromkeys(faltan)) + "."
    if hybrid.pregunta_reformulada and _plain(hybrid.pregunta_reformulada) != _plain(question):
        texto += f"\n\n¿Quieres decir: **{hybrid.pregunta_reformulada}**? Si es así, escríbela o ajústala."
    else:
        texto += "\n\nPor ejemplo: *¿Cuánto creció el IMACEC el último mes?*"
    return texto


# ---------------------------------------------------------------------------
# Fábrica del nodo
# ---------------------------------------------------------------------------

def _pct_es(value: Any) -> Optional[str]:
    try:
        return f"{float(value):.1f}".replace(".", ",") + "%"
    except (TypeError, ValueError):
        return None


def _availability_label(period: str) -> str:
    text = str(period or "")
    meses = ("enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre",
             "noviembre", "diciembre")
    if "-Q" in text:
        return f"{text.split('-Q')[1]}° trimestre de {text[:4]}"
    if len(text) >= 7 and text[4] == "-" and text[5:7].isdigit():
        return f"{meses[int(text[5:7]) - 1]} de {text[:4]}"
    return text


def answer_availability(state: AgentState, hybrid: HybridResult) -> str:
    """"¿Ya se publicó el PIB 2026?" (PLAN_CORRECCIONES_QA_DIC A2): se responde con los DATOS cargados, sin LLM.

    Regla de negocio: el PIB anual de un año existe sólo si están publicados sus 4 trimestres; si no, el último
    PIB anual disponible es el del último año completo. El período llega normalizado del clasificador
    ('2026', '2026-Q3', '2026-10'), sin regex.
    """
    from orchestrator.calendar import CALENDAR_OFFICIAL_URL, PUBLICACIONES, next_by_publication
    from orchestrator.data._tools import _series_records, answer_series_ids

    pubs = list(hybrid.calendario_publicacion or [])
    named = next((x for x in hybrid.series if isinstance(x, dict)), {}) if hybrid.series else {}
    family = "imacec" if ("imacec" in pubs or "imacec" in str(named.get("indicador") or "").lower()) else "pib"
    periodo = str(hybrid.calendario_periodo or "").strip()
    year = periodo[:4] if periodo[:4].isdigit() else ""
    freq = "M" if family == "imacec" else "T"
    prep = prepare_series(state, {"indicador": family, "actividad": None, "region": None, "componente": None,
                                  "frecuencia": freq, "periodo": None, "medida": None, "referencia_sesion": False,
                                  "tipo_calculo": None, "periodo_tipo": "ultimo"})
    obs = (prep or {}).get("obs") or {}
    ids = answer_series_ids(obs.get("series") or [])
    serie = next((x for x in obs.get("series") or [] if str(x.get("series_id")) in ids), None)
    records = _series_records(serie or {}, freq) if serie else []
    periods = [str(r.get("period")) for r in records if r.get("period")]
    if not periods:
        return ("No pude verificar los datos publicados en este momento. Puedes revisarlos en la "
                "[Base de Datos Estadísticos](https://si3.bcentral.cl/Siete/) del Banco Central de Chile.")
    last = periods[-1]
    name = "IMACEC" if family == "imacec" else "PIB"
    by_period = {str(r.get("period")): r for r in records}
    parts: List[str] = []
    if family == "pib" and year and len(periodo) == 4:
        quarters = [p for p in periods if p.startswith(f"{year}-Q")]
        full_years = sorted({p[:4] for p in periods if sum(1 for q in periods if q.startswith(p[:4] + "-Q")) == 4})
        last_full = full_years[-1] if full_years else None
        annual_yoy = None
        try:
            from orchestrator.data._tools import ensure_frequency

            if serie and ensure_frequency(obs, str(serie.get("series_id")), "A"):
                serie_a = next((x for x in obs.get("series") or [] if x.get("series_id") == serie.get("series_id")), {})
                rec = {str(r.get("period")): r for r in _series_records(serie_a, "A")}
                annual_yoy = _pct_es((rec.get(str(year) if len(quarters) == 4 else str(last_full)) or {}).get("yoy_pct"))
        except Exception:  # noqa: BLE001
            annual_yoy = None
        if len(quarters) == 4:
            parts.append(f"Sí. El **PIB {year}** ya está disponible: están publicados sus 4 trimestres."
                         + (f" Creció **{annual_yoy}** respecto al año anterior." if annual_yoy else ""))
        elif quarters:
            parts.append(f"El **PIB {year}** aún no está disponible: se han publicado {len(quarters)} de 4 trimestres "
                         f"(hasta el {_availability_label(quarters[-1])}). El PIB anual se publica cuando están los "
                         f"4 trimestres del año."
                         + (f" El último PIB anual disponible es el de **{last_full}**" if last_full else "")
                         + (f", que creció **{annual_yoy}** respecto al año anterior." if (last_full and annual_yoy)
                            else ("." if last_full else "")))
        else:
            parts.append(f"El **PIB {year}** aún no está disponible: no hay trimestres de {year} publicados."
                         + (f" El último PIB anual disponible es el de **{last_full}**." if last_full else ""))
    elif family == "imacec" and year and len(periodo) == 4:
        months = [p for p in periods if p.startswith(f"{year}-")]
        parts.append(f"Del **IMACEC {year}** están publicados {len(months)} de 12 meses"
                     + (f" (hasta {_availability_label(months[-1])})." if months else "."))
    else:
        target = periodo if periodo in by_period or "-" in periodo else last
        if target in by_period:
            yoy = _pct_es(by_period[target].get("yoy_pct"))
            parts.append(f"Sí. El **{name} de {_availability_label(target)}** ya está publicado"
                         + (f": registró una variación de **{yoy}** respecto al mismo período del año anterior." if yoy else "."))
        else:
            parts.append(f"El **{name} de {_availability_label(target)}** aún no está publicado. El último dato "
                         f"publicado es el de {_availability_label(last)}.")
    try:
        cal_pub = "imacec" if family == "imacec" else "pib_trimestral"
        nxt = next_by_publication([cal_pub]).get(cal_pub)
        if nxt:
            from datetime import date as _date

            fecha = _date.fromisoformat(nxt["fecha_publicacion"]).strftime("%d-%m-%Y")
            parts.append(f"La próxima publicación del {PUBLICACIONES.get(cal_pub, name)} es el **{fecha}**"
                         + (f" ({nxt['titulo']})." if nxt.get("titulo") else "."))
    except Exception:  # noqa: BLE001
        logger.debug("[HYBRID] calendario no disponible para disponibilidad", exc_info=True)
    src = obs.get("source_url") or "https://si3.bcentral.cl/Siete/"
    parts.append(f"**Fuente:** 🔗 [Base de Datos Estadísticos (BDE)]({src}) · "
                 f"[Calendario de publicaciones]({CALENDAR_OFFICIAL_URL}) del Banco Central de Chile.")
    return "\n\n".join(parts)


def deterministic_answer(sub: str, hybrid: HybridResult, question: str) -> str:
    """Respuestas sin LLM: calendario (JSON administrado), historia (Rule19) y proyecciones (Rule22)."""
    if sub == "calendar":
        from orchestrator.calendar import answer_calendar

        return answer_calendar(hybrid.calendario_publicacion, hybrid.calendario_consulta or "proxima",
                               hybrid.calendario_periodo)
    if sub == "history":
        from rules.post_classifier import Rule19_HistoriaPublicacion as R19

        text = R19.build_answer_for_concept(hybrid.historia_concepto) or R19.build_answer(question)
        return text or ("Puedo indicarte desde cuándo se publican el PIB, el IMACEC y sus componentes. "
                        "¿Sobre qué indicador quieres saberlo?")
    from rules.post_classifier import Rule22_ProyeccionesIPoM as R22

    return R22.deterministic_answer()


_IDENTITY_TEXT = (
    "Soy **PIBot**, el asistente económico del Banco Central de Chile. Respondo con las cifras oficiales de la "
    "Base de Datos Estadísticos (BDE) sobre:\n\n"
    "- **PIB e IMACEC**: últimos valores, variaciones, por actividad, por región y por componente del gasto.\n"
    "- **Gráficos y comparaciones** entre series (por ejemplo, el IMACEC con el PIB).\n"
    "- **Metodología**: cómo se calculan, qué miden, desestacionalización y revisiones.\n"
    "- **Calendario** de publicaciones (IMACEC, PIB, IPoM, entre otras).\n\n"
    "Por ejemplo, puedes preguntarme: «¿Cuál fue el último IMACEC?» o «Grafica el PIB desde 2020»."
)


_GASTO_COMPONENTES = ("export", "import", "comercio exterior", "consumo", "inversion", "formacion bruta",
                      "demanda interna", "existencias", "gasto")


def _plain_text(value: Any) -> str:
    import unicodedata

    return unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode().lower()


def _gasto_cuadro() -> Optional[Dict[str, Any]]:
    """Cuadro del gasto del PIB (exportaciones, importaciones, consumo, inversión) desde el data_store."""
    from . import data as data_mod

    for path in sorted(data_mod._DATA_STORE_DIR.glob("gasto_del_producto_interno_bruto_volumen*_T.json")):
        if "desestacionalizado" in path.name:
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            return {"source_url": payload.get("source_url"), "cuadro_name": payload.get("cuadro_name")}
        except (OSError, ValueError):
            continue
    return None


def fixed_answer(sub: str, state: AgentState, series: List[Dict[str, Any]]) -> str:
    """Respuestas deterministas sin LLM: identidad de PIBot, cifras que la BDE no publica y ubicación de cuadros."""
    if sub == "identity":
        return _IDENTITY_TEXT
    if sub == "not_published":
        from rules.post_classifier import Rule22_ProyeccionesIPoM as R22

        return (
            "Esa cifra **no se publica en la Base de Datos Estadísticos** ni forma parte de las Cuentas Nacionales: el "
            "PIB tendencial (o potencial) y la brecha de actividad son **estimaciones no observables**, no estadísticas "
            "compiladas. El Banco Central presenta sus estimaciones en el Informe de Política Monetaria (IPoM): "
            f"🔗 [Informe de Política Monetaria]({R22.URL_IPOM}).\n\n"
            "Si quieres, puedo darte el PIB efectivo (trimestral o anual) o su variación."
        )
    # location: enlace directo al cuadro de la BDE (sin explicación adicional)
    from orchestrator.data.response import _BDE_SERIES_BROWSER_URL

    items = [s for s in series if isinstance(s, dict)] or [{}]

    def _locate(it: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not it:
            return None
        comp = _plain_text(it.get("componente") or it.get("actividad") or "")
        if comp and any(k in comp for k in _GASTO_COMPONENTES) and not it.get("region"):
            gasto = _gasto_cuadro()
            if gasto:
                return {"obs": gasto, "match": {}}
        return prepare_series(state, it)

    prepared = list(_POOL.map(_locate, items))
    links: List[str] = []
    seen: set = set()
    missing: List[str] = []
    for item, prep in zip(items, prepared):
        label = series_label(item) if item else "esas cifras"
        obs = (prep or {}).get("obs") or {}
        url, name = obs.get("source_url"), obs.get("cuadro_name")
        # Pidió una apertura regional y el cuadro encontrado no es regional: no se ofrece como si lo fuera.
        if item and item.get("region") and "regi" not in _plain_text(name or ""):
            comp = item.get("componente") or item.get("actividad") or item.get("indicador") or "esa serie"
            missing.append(f"{comp} por región")
            continue
        if not url:
            missing.append(label)
            continue
        if url in seen:
            continue
        seen.add(url)
        links.append(f"- 🔗 [{name or label}]({url})")
    parts: List[str] = []
    if links:
        parts.append("Puedes encontrar esas cifras en la Base de Datos Estadísticos (BDE) del Banco Central:\n\n" + "\n".join(links))
    if missing:
        parts.append(f"No tengo un cuadro para {', '.join(missing)} en mi base. Puedes buscarlo en el 🔗 "
                     f"[Catálogo BDE]({_BDE_SERIES_BROWSER_URL}).")
    return "\n\n".join(parts)


def make_hybrid_node(data_node: Callable[..., Dict[str, Any]], rag_adapter: Any = None):
    retriever = getattr(rag_adapter, "_retriever", None)

    def hybrid_node(state: AgentState, *, writer: Optional[StreamWriter] = None):
        info = state.get("hybrid") or {}
        route = info.get("route") or {}
        sub = route.get("sub")
        result_llm = HybridResult.from_dict(info.get("result")) or HybridResult()
        series = list(route.get("series") or result_llm.series)
        question = state.get("question", "")
        logger.info("[HYBRID] sub=%s series=%d rule=%s", sub, len(series), route.get("rule"))

        if sub == "clarify":
            text = build_clarification(result_llm, question)
            _emit_stream_chunk(text, writer)
            return {"output": text, "route_decision": "hybrid"}

        if sub == "freq_unsupported":
            from orchestrator.classifier.hybrid import unsupported_message

            seen, parts = set(), []
            for item in series:
                msg = unsupported_message(item.get("indicador"), item.get("frecuencia"))
                if msg not in seen:
                    seen.add(msg)
                    parts.append(msg)
            text = "\n\n".join(parts) or "Esa frecuencia no existe para el indicador consultado."
            _emit_stream_chunk(text, writer)
            return {"output": text, "route_decision": "hybrid"}

        if sub in ("identity", "not_published", "location"):
            text = fixed_answer(sub, state, series)
            _emit_stream_chunk(text, writer)
            return {"output": text, "route_decision": "hybrid"}

        if sub == "calendar" and result_llm.calendario_consulta == "disponibilidad":
            text = answer_availability(state, result_llm)
            _emit_stream_chunk(text, writer)
            return {"output": text, "route_decision": "hybrid"}

        if sub in ("calendar", "history", "projection"):
            text = deterministic_answer(sub, result_llm, question)
            _emit_stream_chunk(text, writer)
            return {"output": text, "route_decision": "hybrid"}

        if sub == "analysis":
            with debug_timing.phase("hybrid.analysis.context"):
                observations, ids, faltantes = _analysis_observations(state, route, series)
            if not observations and not series and not result_llm.datos:
                # Pregunta conceptual con cifras que da el usuario ("si minería aporta 0,8 pp…"): se razona sin datos.
                with debug_timing.phase("hybrid.analysis.llm"):
                    text = _stream_analysis(question, state.get("conversation_history") or [],
                                            {"series": [], "nota": "Pregunta conceptual: usa sólo las cifras que da el "
                                             "usuario; no hace falta consultar series."}, result_llm.complejidad, writer)
                return {"output": text, "route_decision": "hybrid"}
            if not observations:
                missing = ", ".join(faltantes) if faltantes else "las series pedidas"
                from orchestrator.data.response import _BDE_SERIES_BROWSER_URL

                text = (f"No encontré {missing} en la Base de Datos Estadísticos. Puedes buscarla en 🔗 "
                        f"[Catálogo BDE]({_BDE_SERIES_BROWSER_URL}) o indicarme el indicador y el período.")
                _emit_stream_chunk(text, writer)
                return {"output": text, "route_decision": "hybrid"}
            from orchestrator.data.view import build_turn_view

            _metric = build_turn_view(hybrid_series=series).metric   # medida pedida > variación anual
            context = build_analysis_context(observations, ids, metric=_metric, faltantes=faltantes)
            with debug_timing.phase("hybrid.analysis.llm"):
                text = _stream_analysis(question, state.get("conversation_history") or [], context,
                                        result_llm.complejidad, writer)
            if len(context.get("fuentes") or []) >= 2:
                links, seen = [], set()
                for f in context["fuentes"]:
                    if f.get("source_url") and f["source_url"] not in seen:
                        seen.add(f["source_url"])
                        links.append(f"🔗 [{f.get('serie') or f.get('cuadro')}]({f['source_url']})")
                footer = ("\n\n**Fuentes:** " + " · ".join(links)
                          + " — Base de Datos Estadísticos (BDE) del Banco Central de Chile.") if links else ""
                if footer:
                    _emit_stream_chunk(footer, writer)
                    text += footer
            elif context.get("source_url"):
                footer = f"\n\n**Fuente:** 🔗 [Base de Datos Estadísticos (BDE)]({context['source_url']}) del Banco Central de Chile."
                _emit_stream_chunk(footer, writer)
                text += footer
            return {"output": text, "route_decision": "hybrid"}

        if sub == "data_rag":
            normalized = getattr(state.get("classification"), "normalized", None) or {}
            future: Future = _POOL.submit(retrieve_rag_context, retriever, question, normalized)
            holder: Dict[str, Any] = {}
            try:
                from orchestrator.runtime import emit_substage
            except ImportError:  # progreso opcional (PLAN_AJUSTES_3 §2.1)
                def emit_substage(*_a, **_k):
                    return None

            emit_substage("hybrid.rag", "Recuperando la metodología", "start", writer, icon="docs")
            rag_t0 = time.perf_counter()

            def extra_text() -> str:   # data_node la llama cuando ya buscó el cuadro (paralelo real)
                try:
                    rag = future.result(timeout=float(os.getenv("HYBRID_RAG_TIMEOUT_S", "15")))
                finally:
                    emit_substage("hybrid.rag", "Recuperando la metodología", "end", writer, icon="docs",
                                  ok=future.done() and future.exception() is None,
                                  ms=(time.perf_counter() - rag_t0) * 1000.0)
                holder["rag"] = rag
                return rag_extra_system(rag)

            named = [s for s in series if not s.get("referencia_sesion")]
            if len(series) >= 2:
                result = (run_consolidated(data_node, state, series, writer, last_extra=extra_text)
                          or run_series_sequence(data_node, state, series, writer, last_extra=extra_text))
            else:
                sub_state = state_for_series(state, named[0] if named else None, extra=extra_text,
                                             reuse_workspace=bool(route.get("reuse_workspace")))
                with debug_timing.phase("hybrid.data_rag.data"):
                    result = data_node(sub_state, writer=writer) or {}
            rag = holder.get("rag") or (future.result() if future.done() else {})
            # Cita por respaldo (PLAN_RAG_DETALLE): las fuentes son las que respaldan el texto respondido.
            if rag and rag.get("docs"):
                try:
                    from orchestrator.rag import admin as retrieval_trace

                    if retrieval_trace.enabled():
                        trace = retrieval_trace.build_trace(question, str(result.get("output") or ""), rag["docs"],
                                                            session_id=state.get("session_id"), route="data_rag")
                        if trace:
                            _emit_ui_event(retrieval_trace.ui_event(trace), writer)
                            if trace.get("citas"):
                                rag = {**rag, "sources": retrieval_trace.footer_sources(trace)}
                except Exception:  # noqa: BLE001
                    logger.warning("[HYBRID] traza RAG no disponible", exc_info=True)
            footer = _methodology_footer(rag, question) if rag else ""
            if footer and footer not in str(result.get("output") or ""):
                _emit_stream_chunk(footer, writer)
                result["output"] = str(result.get("output") or "") + footer
            result["route_decision"] = "hybrid"
            return result

        # data_multi (por defecto): una sola redacción; respaldo secuencial si la fusión no aplica.
        force = bool(route.get("force_plot"))
        result = (run_consolidated(data_node, state, series, writer, force_plot=force)
                  or run_series_sequence(data_node, state, series, writer, force_plot=force))
        result["route_decision"] = "hybrid"
        return result

    return hybrid_node
