"""Traza RAG por respuesta y cita del documento que respalda el texto (PLAN_RAG_DETALLE §2.3).

Problema: el pie de fuentes tomaba los 3 primeros documentos **por orden de recuperación**, no los que respaldan
la respuesta (``doc_base`` sale primero pero no tiene enlace; la nota técnica del IMACEC y Cuentas Nacionales
empataban y la fuente cambiaba con una mayúscula).

Solución determinista (sin regex):
1. Los fragmentos recuperados se buscan en la base (por id del embedding o por texto) para obtener su vector.
2. Se vectoriza en una sola llamada la PREGUNTA y la RESPUESTA con el modelo del bot.
3. ``score_pregunta`` = similitud fragmento/pregunta (la del retriever); ``respaldo`` = similitud fragmento/respuesta.
4. Se citan los documentos citables cuyos fragmentos más respaldan la respuesta (cerca del mejor, hasta 3).
   ``doc_base`` (sin enlace) y los no citables (``_NON_CITABLE_DOC_IDS``) van al detalle, no al pie.
5. Se registra en ``rag_retrieval_log`` (asíncrono, nunca bloquea) para el ranking de documentos del panel.

Flag ``RAG_CITE_BY_SUPPORT`` (default 1): con 0 se vuelve a la cita por orden de recuperación.
"""
from __future__ import annotations

import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Sequence

logger = logging.getLogger(__name__)

_LOG_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="rag-trace")
MAX_CITES = int(os.getenv("RAG_FOOTER_MAX_SOURCES", "2"))
SUPPORT_MARGIN = float(os.getenv("RAG_CITE_SUPPORT_MARGIN", "0.06"))
SUPPORT_MIN = float(os.getenv("RAG_CITE_SUPPORT_MIN", "0.30"))


def enabled() -> bool:
    return os.getenv("RAG_CITE_BY_SUPPORT", "1").strip().lower() not in {"0", "false", "no", "off"}


def source_type(meta: Dict[str, Any]) -> Dict[str, str]:
    """Tipo de fuente desde los metadatos existentes (sin recargar nada)."""
    link = str(meta.get("link") or "").strip().lower()
    path = str(meta.get("doc_path") or meta.get("source") or "").lower()
    if str(meta.get("origen") or "") == "panel":
        tipo, loader = "panel", "panel /sync"
    elif ".xls" in path:
        tipo, loader = "faq", "load_excel_facts.py"
    elif ".pdf" in link:
        tipo, loader = "pdf", "load_txt_rag.py"
    elif link.startswith("http"):
        tipo, loader = "web", "load_txt_rag.py"
    else:
        tipo, loader = "otro", "load_txt_rag.py"
    labels = {"pdf": "Documento PDF", "web": "Página web", "faq": "Preguntas frecuentes (Excel)",
              "panel": "Cargado en el panel", "otro": "Documento"}
    return {"tipo": tipo, "tipo_texto": labels[tipo], "loader": loader}


def citable(meta: Dict[str, Any]) -> Dict[str, Any]:
    from orchestrator.llm.llm_adapter import _NON_CITABLE_DOC_IDS

    doc_id = str(meta.get("doc_id") or "").strip().lower()
    if not str(meta.get("link") or "").strip():
        return {"citable": False, "motivo": "sin enlace público"}
    if doc_id in _NON_CITABLE_DOC_IDS:
        return {"citable": False, "motivo": "excluido del pie por regla (documentación interna)"}
    return {"citable": True, "motivo": None}


def _doc_key(doc: Any) -> Dict[str, Any]:
    meta = dict(getattr(doc, "metadata", None) or {})
    return {"id": getattr(doc, "id", None), "text": getattr(doc, "page_content", "") or "", "meta": meta}


def _vectors_for(items: List[Dict[str, Any]]) -> List[Optional[List[float]]]:
    """Vectores guardados de los fragmentos recuperados (por id del embedding; si no, por texto)."""
    from orchestrator.rag import admin as doc_admin

    out: List[Optional[List[float]]] = [None] * len(items)
    try:
        with doc_admin._connect() as conn, conn.cursor() as cur:
            col = doc_admin._collection_uuid(cur, doc_admin.collection_names()["prod"], create=False)
            if not col:
                return out
            for i, it in enumerate(items):
                if it.get("id"):
                    cur.execute("SELECT embedding::text FROM langchain_pg_embedding WHERE id = %s", (str(it["id"]),))
                else:
                    cur.execute("SELECT embedding::text FROM langchain_pg_embedding WHERE collection_id = %s "
                                "AND document = %s LIMIT 1", (col, it["text"]))
                row = cur.fetchone()
                if row and row[0]:
                    out[i] = [float(x) for x in row[0].strip("[]").split(",")]
    except Exception:  # noqa: BLE001
        logger.warning("[RAG_TRACE] no se pudieron leer los vectores de los fragmentos", exc_info=True)
    return out


def build_trace(question: str, answer: str, docs: Sequence[Any], *, session_id: Optional[str] = None,
                route: str = "rag", log: bool = True) -> Optional[Dict[str, Any]]:
    """Traza de la respuesta: fragmentos recuperados con puntaje y respaldo, y las citas correctas."""
    if not docs:
        return None
    from orchestrator.rag import admin as doc_admin

    items = [_doc_key(d) for d in docs]
    stored = _vectors_for(items)
    try:
        qv, av = doc_admin.embed_texts([question or "", (answer or "")[:6000]])
    except Exception:  # noqa: BLE001
        logger.warning("[RAG_TRACE] no se pudo vectorizar pregunta/respuesta", exc_info=True)
        return None
    recuperados: List[Dict[str, Any]] = []
    for rank, (it, vec) in enumerate(zip(items, stored), start=1):
        meta = it["meta"]
        cit = citable(meta)
        recuperados.append({
            "rank": rank,
            "doc_id": meta.get("doc_id"),
            "docname": meta.get("docname") or meta.get("doc_id") or "documento",
            "link": meta.get("link") or "",
            "chunk_id": meta.get("chunk_id") or (f"fila {meta.get('row')}" if meta.get("row") is not None else None),
            **source_type(meta),
            "score_pregunta": round(doc_admin._cosine(vec, qv), 4) if vec else None,
            "respaldo": round(doc_admin._cosine(vec, av), 4) if vec else None,
            "fragmento": it["text"][:500],
            "citable": cit["citable"],
            "motivo_no_cita": cit["motivo"],
            "citado": False,
        })
    # Citas: documentos citables con mayor respaldo de la respuesta (cerca del mejor), uno por documento.
    candidates = sorted([r for r in recuperados if r["citable"] and r["respaldo"] is not None],
                        key=lambda r: r["respaldo"], reverse=True)
    citas: List[Dict[str, Any]] = []
    best = candidates[0]["respaldo"] if candidates else None
    seen: set = set()
    for r in candidates:
        if r["doc_id"] in seen:
            continue
        if citas and (r["respaldo"] < best - SUPPORT_MARGIN or r["respaldo"] < SUPPORT_MIN):
            break
        seen.add(r["doc_id"])
        r["citado"] = True
        citas.append({k: r[k] for k in ("doc_id", "docname", "link", "tipo", "tipo_texto", "chunk_id", "fragmento", "respaldo")})
        if len(citas) >= MAX_CITES:
            break
    for r in recuperados:
        if r["citado"] or not r["citable"]:
            continue
        r["motivo_no_cita"] = ("mismo documento ya citado" if r["doc_id"] in seen
                               else "respalda menos la respuesta que los citados")
    top = max((r for r in recuperados if r["respaldo"] is not None), key=lambda r: r["respaldo"], default=None)
    trace = {
        "route": route,
        "citas": citas,
        "recuperados": recuperados,
        "respaldo_principal": ({"docname": top["docname"], "citable": top["citable"], "respaldo": top["respaldo"]}
                               if top else None),
    }
    if log:
        _LOG_POOL.submit(_log_trace, question, session_id, route, recuperados)
    return trace


def _log_trace(question: str, session_id: Optional[str], route: str, recuperados: List[Dict[str, Any]]) -> None:
    from orchestrator.rag import admin as doc_admin

    try:
        with doc_admin._connect() as conn, conn.cursor() as cur:
            _ensure_table(cur)
            for r in recuperados:
                cur.execute(
                    "INSERT INTO rag_retrieval_log (session_id, route, pregunta, doc_id, chunk_id, rank, score, respaldo, citado) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (session_id, route, (question or "")[:500], r.get("doc_id"), r.get("chunk_id"), r.get("rank"),
                     r.get("score_pregunta"), r.get("respaldo"), bool(r.get("citado"))),
                )
            days = int(os.getenv("RAG_RETRIEVAL_LOG_DAYS", "90"))
            cur.execute("DELETE FROM rag_retrieval_log WHERE ts < now() - make_interval(days => %s)", (days,))
    except Exception:  # noqa: BLE001
        logger.warning("[RAG_TRACE] no se pudo registrar la traza", exc_info=True)


def _ensure_table(cur) -> None:
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS rag_retrieval_log (
            id BIGSERIAL PRIMARY KEY,
            ts TIMESTAMPTZ NOT NULL DEFAULT now(),
            session_id TEXT,
            route TEXT,
            pregunta TEXT,
            doc_id TEXT,
            chunk_id TEXT,
            rank INTEGER,
            score REAL,
            respaldo REAL,
            citado BOOLEAN
        )
        """
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_rag_retrieval_doc_ts ON rag_retrieval_log(doc_id, ts DESC)")


def ranking(days: int = 30) -> List[Dict[str, Any]]:
    from orchestrator.rag import admin as doc_admin

    with doc_admin._connect() as conn, conn.cursor() as cur:
        _ensure_table(cur)
        cur.execute(
            "SELECT doc_id, count(*), count(*) FILTER (WHERE citado), avg(rank), avg(score), avg(respaldo), "
            "count(DISTINCT pregunta) FROM rag_retrieval_log WHERE ts > now() - make_interval(days => %s) "
            "GROUP BY doc_id ORDER BY count(*) FILTER (WHERE citado) DESC, count(*) DESC",
            (days,),
        )
        return [{"doc_id": r[0], "recuperado": int(r[1]), "citado": int(r[2]),
                 "posicion_promedio": round(float(r[3]), 1) if r[3] is not None else None,
                 "similitud_promedio": round(float(r[4]), 3) if r[4] is not None else None,
                 "respaldo_promedio": round(float(r[5]), 3) if r[5] is not None else None,
                 "preguntas": int(r[6])} for r in cur.fetchall()]


def document_usage(doc_id: str, days: int = 30) -> Dict[str, Any]:
    from orchestrator.rag import admin as doc_admin

    with doc_admin._connect() as conn, conn.cursor() as cur:
        _ensure_table(cur)
        cur.execute("SELECT count(*), count(*) FILTER (WHERE citado), avg(rank) FROM rag_retrieval_log "
                    "WHERE doc_id = %s AND ts > now() - make_interval(days => %s)", (doc_id, days))
        tot = cur.fetchone()
        cur.execute("SELECT pregunta, count(*), bool_or(citado), max(ts) FROM rag_retrieval_log WHERE doc_id = %s "
                    "AND ts > now() - make_interval(days => %s) GROUP BY pregunta ORDER BY count(*) DESC, max(ts) DESC LIMIT 15",
                    (doc_id, days))
        preguntas = [{"pregunta": a, "veces": int(b), "citado": bool(c), "ultima": d.isoformat(timespec="seconds")}
                     for a, b, c, d in cur.fetchall()]
        cur.execute("SELECT chunk_id, count(*), avg(respaldo) FROM rag_retrieval_log WHERE doc_id = %s "
                    "AND ts > now() - make_interval(days => %s) AND chunk_id IS NOT NULL GROUP BY chunk_id "
                    "ORDER BY count(*) DESC LIMIT 5", (doc_id, days))
        frag_rows = cur.fetchall()
        prod = doc_admin._collection_uuid(cur, doc_admin.collection_names()["prod"], create=False)
        fragmentos = []
        for chunk_id, veces, resp in frag_rows:
            texto = None
            if prod:
                cur.execute("SELECT document FROM langchain_pg_embedding WHERE collection_id = %s AND "
                            "cmetadata->>'doc_id' = %s AND (cmetadata->>'chunk_id' = %s OR 'fila ' || (cmetadata->>'row') = %s) LIMIT 1",
                            (prod, doc_id, chunk_id, chunk_id))
                row = cur.fetchone()
                texto = (row[0] or "")[:600] if row else None
            fragmentos.append({"chunk_id": chunk_id, "veces": int(veces),
                               "respaldo_promedio": round(float(resp), 3) if resp is not None else None, "texto": texto})
    return {
        "dias": days,
        "recuperado": int(tot[0] or 0), "citado": int(tot[1] or 0),
        "posicion_promedio": round(float(tot[2]), 1) if tot[2] is not None else None,
        "preguntas": preguntas, "fragmentos": fragmentos,
    }


def footer_sources(trace: Optional[Dict[str, Any]]) -> List[Dict[str, str]]:
    """Fuentes para ``_build_methodology_footer`` desde las citas por respaldo."""
    return [{"docname": c["docname"], "link": c["link"]} for c in (trace or {}).get("citas") or [] if c.get("link")]


def ui_event(trace: Dict[str, Any]) -> Dict[str, Any]:
    """Evento SSE ``sources``: citas para el chat + recuperados completos para /debug."""
    return {"type": "sources", **json.loads(json.dumps(trace, ensure_ascii=False, default=str))}


# ====================================================================================================
# Antes: orchestrator/rag/doc_admin.py
# ====================================================================================================
# """Administración de documentos de la base vectorial (RAG) desde el panel /sync (PLAN_RAG_SYNC).
#
# Flujo: subir → vista previa → borrador (colección ``<base>_staging``) → validación automática → publicar en la
# colección de producción (``RAG_PGVECTOR_COLLECTION``, por defecto ``methodology``). La versión anterior de un
# documento y los documentos retirados pasan a ``<base>_archive`` (nunca se borran) y se pueden restaurar.
#
# - Mismo esquema de metadatos y misma fragmentación que ``bc-pibot-db-main/load_txt_rag.py`` (900/120, mínimo
# 120 caracteres): un documento cargado desde el panel es indistinguible de uno del manifest.
# - Mismo espacio vectorial: los vectores se generan con el MISMO modelo de embeddings del bot (API de OpenAI,
# ``rag_factory._embeddings``). Antes de crear un borrador se ejecuta una prueba: se re-vectorizan fragmentos
# existentes y se exige similitud coseno ≥ 0,99 con los guardados y las mismas dimensiones.
# - Publicar, retirar y restaurar MUEVEN filas entre colecciones (``UPDATE collection_id``) en una transacción:
# no se recalculan embeddings y la operación es atómica.
# - Cada acción queda en la tabla ``rag_admin_log`` (traza del panel).
# """

import hashlib
import io
import json
import logging
import math
import os
import re
import unicodedata
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

CHUNK_SIZE = int(os.getenv("RAG_CHUNK_SIZE", "900"))
CHUNK_OVERLAP = int(os.getenv("RAG_CHUNK_OVERLAP", "120"))
MIN_CHARS = int(os.getenv("RAG_MIN_CHARS", "120"))
MAX_UPLOAD_MB = float(os.getenv("RAG_UPLOAD_MAX_MB", "10"))
SPACE_MIN_COSINE = 0.99
VALIDATION_TOP_K = 5
_DOC_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_\-]{1,63}$")
_URL_RE = re.compile(r"^https?://[^\s]+$")


class RagAdminError(ValueError):
    """Error de validación con mensaje para el usuario del panel."""


# ── Conexión y colecciones ─────────────────────────────────────────────

def _dsn() -> str:
    dsn = os.getenv("RAG_PGVECTOR_URL") or os.getenv("PG_DSN") or ""
    if not dsn:
        raise RagAdminError("No hay base vectorial configurada (RAG_PGVECTOR_URL / PG_DSN).")
    return dsn.replace("postgresql+psycopg://", "postgresql://")


def _connect():
    import psycopg

    return psycopg.connect(_dsn(), connect_timeout=5)


def collection_names() -> Dict[str, str]:
    base = os.getenv("RAG_PGVECTOR_COLLECTION", "methodology")
    return {"prod": base, "staging": f"{base}_staging", "archive": f"{base}_archive"}


def _collection_uuid(cur, name: str, create: bool = True) -> Optional[str]:
    cur.execute("SELECT uuid FROM langchain_pg_collection WHERE name = %s", (name,))
    row = cur.fetchone()
    if row:
        return str(row[0])
    if not create:
        return None
    new = str(uuid.uuid4())
    cur.execute("INSERT INTO langchain_pg_collection (uuid, name, cmetadata) VALUES (%s, %s, %s)",
                (new, name, json.dumps({"creado_por": "panel_sync"})))
    return new


def _ensure_log_table(cur) -> None:
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS rag_admin_log (
            id BIGSERIAL PRIMARY KEY,
            ts TIMESTAMPTZ NOT NULL DEFAULT now(),
            actor TEXT,
            accion TEXT NOT NULL,
            doc_id TEXT,
            version TEXT,
            fragmentos INTEGER,
            embedding_model TEXT,
            resultado TEXT,
            detalle JSONB
        )
        """
    )


def log_action(actor: str, accion: str, doc_id: Optional[str] = None, *, version: Optional[str] = None,
               fragmentos: Optional[int] = None, resultado: str = "ok", detalle: Optional[Dict[str, Any]] = None) -> None:
    """Traza del panel. Nunca lanza: un error de log no debe romper la operación."""
    try:
        with _connect() as conn, conn.cursor() as cur:
            _ensure_log_table(cur)
            cur.execute(
                "INSERT INTO rag_admin_log (actor, accion, doc_id, version, fragmentos, embedding_model, resultado, detalle) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                (actor, accion, doc_id, version, fragmentos, embedding_model_name(), resultado,
                 json.dumps(detalle or {}, ensure_ascii=False, default=str)),
            )
    except Exception:  # noqa: BLE001
        logger.warning("[RAG_ADMIN] no se pudo registrar %s %s", accion, doc_id, exc_info=True)


def read_log(limit: int = 100, doc_id: Optional[str] = None) -> List[Dict[str, Any]]:
    with _connect() as conn, conn.cursor() as cur:
        _ensure_log_table(cur)
        if doc_id:
            cur.execute("SELECT ts, actor, accion, doc_id, version, fragmentos, embedding_model, resultado, detalle "
                        "FROM rag_admin_log WHERE doc_id = %s ORDER BY ts DESC LIMIT %s", (doc_id, limit))
        else:
            cur.execute("SELECT ts, actor, accion, doc_id, version, fragmentos, embedding_model, resultado, detalle "
                        "FROM rag_admin_log ORDER BY ts DESC LIMIT %s", (limit,))
        cols = ["ts", "actor", "accion", "doc_id", "version", "fragmentos", "embedding_model", "resultado", "detalle"]
        return [{**dict(zip(cols, r)), "ts": r[0].isoformat(timespec="seconds")} for r in cur.fetchall()]


# ── Embeddings (mismo modelo del bot) ──────────────────────────────────

def embedding_model_name() -> str:
    return os.getenv("OPENAI_EMBEDDINGS_MODEL") or os.getenv("OPENAI_MODEL") or "text-embedding-3-large"


_EMBEDDER: Any = None


def _embedder() -> Any:
    global _EMBEDDER
    if _EMBEDDER is None:
        from orchestrator.rag.rag_factory import _embeddings

        _EMBEDDER = _embeddings()
        if _EMBEDDER is None:
            raise RagAdminError("No se pudo crear el cliente de embeddings (OPENAI_EMBEDDINGS_MODEL).")
    return _EMBEDDER


def embed_texts(texts: Sequence[str]) -> List[List[float]]:
    return [list(map(float, v)) for v in _embedder().embed_documents(list(texts))]


def embed_query(text: str) -> List[float]:
    return list(map(float, _embedder().embed_query(text)))


def _vec_literal(vec: Sequence[float]) -> str:
    return "[" + ",".join(f"{x:.8f}" for x in vec) + "]"


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def check_vector_space(samples: int = 3) -> Dict[str, Any]:
    """Prueba de espacio vectorial: re-vectoriza fragmentos de producción y compara con los guardados."""
    names = collection_names()
    with _connect() as conn, conn.cursor() as cur:
        prod = _collection_uuid(cur, names["prod"], create=False)
        if not prod:
            return {"ok": True, "dimensiones": None, "similitudes": [], "modelo": embedding_model_name(),
                    "detalle": "La colección de producción está vacía: no hay vectores con qué comparar."}
        cur.execute("SELECT document, embedding::text FROM langchain_pg_embedding WHERE collection_id = %s "
                    "ORDER BY id LIMIT %s", (prod, samples))
        rows = cur.fetchall()
    stored = [(doc, [float(x) for x in emb.strip("[]").split(",")]) for doc, emb in rows]
    fresh = embed_texts([doc for doc, _ in stored]) if stored else []
    sims = [round(_cosine(s, f), 4) for (_, s), f in zip(stored, fresh)]
    dims_stored = len(stored[0][1]) if stored else None
    dims_new = len(fresh[0]) if fresh else None
    ok = bool(stored) and dims_stored == dims_new and min(sims) >= SPACE_MIN_COSINE
    return {
        "ok": ok,
        "modelo": embedding_model_name(),
        "dimensiones": dims_stored,
        "dimensiones_modelo": dims_new,
        "similitudes": sims,
        "detalle": (f"Mismo espacio vectorial: {len(sims)} fragmentos re-vectorizados con similitud mínima "
                    f"{min(sims):.4f} y {dims_stored} dimensiones." if ok else
                    f"El modelo actual no reproduce los vectores guardados (dimensiones {dims_stored} vs {dims_new}, "
                    f"similitudes {sims}). No se puede cargar sin reindexar toda la colección."),
    }


# ── Lectura y fragmentación ────────────────────────────────────────────

def extract_text(filename: str, data: bytes) -> str:
    if len(data) > MAX_UPLOAD_MB * 1024 * 1024:
        raise RagAdminError(f"El archivo supera el máximo de {MAX_UPLOAD_MB:g} MB.")
    name = filename.lower()
    if name.endswith((".txt", ".md")):
        for enc in ("utf-8", "latin-1"):
            try:
                return data.decode(enc)
            except UnicodeDecodeError:
                continue
    if name.endswith(".docx"):
        import docx

        document = docx.Document(io.BytesIO(data))
        return "\n".join(p.text for p in document.paragraphs)
    if name.endswith(".pdf"):
        try:
            from pypdf import PdfReader
        except ImportError as exc:  # pragma: no cover - depende de la imagen
            raise RagAdminError("Lectura de PDF no disponible en este despliegue (falta pypdf). Sube .txt o .docx.") from exc
        reader = PdfReader(io.BytesIO(data))
        return "\n".join((page.extract_text() or "") for page in reader.pages)
    raise RagAdminError("Formato no soportado: usa .txt, .md, .docx o .pdf.")


def _normalize_text(text: str) -> str:
    text = unicodedata.normalize("NFC", text.replace("\r\n", "\n").replace("\r", "\n"))
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def chunk_text(text: str) -> List[str]:
    try:
        from langchain_text_splitters import RecursiveCharacterTextSplitter

        return RecursiveCharacterTextSplitter(chunk_size=CHUNK_SIZE, chunk_overlap=CHUNK_OVERLAP).split_text(text)
    except ImportError:  # pragma: no cover
        step = max(1, CHUNK_SIZE - CHUNK_OVERLAP)
        return [text[i:i + CHUNK_SIZE].strip() for i in range(0, len(text), step) if text[i:i + CHUNK_SIZE].strip()]


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _readable_ratio(text: str) -> float:
    if not text:
        return 0.0
    ok = sum(1 for ch in text if ch.isalnum() or ch.isspace() or ch in ".,;:¿?¡!()-%$/\"'«»–—")
    return ok / len(text)


_SPANISH_HINTS = (" de ", " la ", " el ", " que ", " en ", " los ", " del ", " las ", " por ", " para ")


def _looks_spanish(text: str) -> bool:
    sample = f" {text[:4000].lower()} "
    return sum(sample.count(w) for w in _SPANISH_HINTS) >= 10


def slugify(value: str) -> str:
    plain = unicodedata.normalize("NFKD", value or "").encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "_", plain).strip("_")[:64]


def _clean_meta(meta: Dict[str, Any]) -> Dict[str, Any]:
    doc_id = slugify(str(meta.get("doc_id") or meta.get("docname") or ""))
    if not _DOC_ID_RE.match(doc_id or ""):
        raise RagAdminError("Identificador inválido: usa letras minúsculas, números y guiones bajos (2 a 64).")
    tags = meta.get("tags") or []
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(",") if t.strip()]
    return {
        "doc_id": doc_id,
        "docname": str(meta.get("docname") or "").strip()[:200],
        "link": str(meta.get("link") or "").strip()[:500],
        "topic": str(meta.get("topic") or "metodologia").strip()[:40] or "metodologia",
        "version": str(meta.get("version") or datetime.now().strftime("%Y.%m.%d")).strip()[:40],
        "tags": [str(t)[:30] for t in tags][:10],
        "language": "es",
    }


def build_chunks(filename: str, data: bytes, meta: Dict[str, Any], actor: str = "sync") -> Dict[str, Any]:
    """Texto → fragmentos aceptados/rechazados con los metadatos del loader (sin tocar la base)."""
    clean = _clean_meta(meta)
    text = _normalize_text(extract_text(filename, data))
    doc_hash = _sha256(text)
    accepted: List[Dict[str, Any]] = []
    rejected: List[Dict[str, Any]] = []
    seen: set = set()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for idx, piece in enumerate(chunk_text(text)):
        piece = piece.strip()
        checksum = _sha256(f"{clean['doc_id']}-{idx}-{piece}")
        reason = None
        if len(piece) < MIN_CHARS:
            reason = f"menos de {MIN_CHARS} caracteres"
        elif piece in seen:
            reason = "fragmento duplicado"
        elif _readable_ratio(piece) < 0.85:
            reason = "texto ilegible (posible error de extracción)"
        if reason:
            rejected.append({"index": idx, "motivo": reason, "texto": piece[:200]})
            continue
        seen.add(piece)
        chunk_id = f"{clean['doc_id']}-{len(accepted):04d}"
        accepted.append({
            "text": piece,
            "metadata": {
                "doc_id": clean["doc_id"], "doc_version": clean["version"], "doc_hash": doc_hash,
                "chunk_id": chunk_id, "topic": clean["topic"], "chunk_topics": [clean["topic"]],
                "tags": clean["tags"], "language": "es", "source": f"panel:{filename}",
                "char_count": len(piece), "checksum": checksum, "docname": clean["docname"], "link": clean["link"],
                "embedding_model": embedding_model_name(), "origen": "panel", "loaded_at": now, "loaded_by": actor,
            },
        })
    return {"meta": clean, "text": text, "doc_hash": doc_hash, "accepted": accepted, "rejected": rejected}


# ── Consultas sobre colecciones ────────────────────────────────────────

def list_documents(scope: str = "prod") -> List[Dict[str, Any]]:
    names = collection_names()
    if scope not in names:
        raise RagAdminError("scope debe ser prod, staging o archive.")
    with _connect() as conn, conn.cursor() as cur:
        col = _collection_uuid(cur, names[scope], create=False)
        if not col:
            return []
        cur.execute(
            """
            SELECT cmetadata->>'doc_id', COALESCE(cmetadata->>'archive_batch', ''),
                   max(cmetadata->>'docname'), max(cmetadata->>'doc_version'), max(cmetadata->>'topic'),
                   max(cmetadata->>'link'), max(cmetadata->>'origen'), max(cmetadata->>'loaded_at'),
                   max(cmetadata->>'loaded_by'), max(cmetadata->>'archived_at'), count(*), sum(length(document)),
                   max(cmetadata->>'embedding_model'), max(cmetadata->>'validacion_veredicto'),
                   max(cmetadata->>'source'), max(cmetadata->>'doc_path')
            FROM langchain_pg_embedding WHERE collection_id = %s
            GROUP BY 1, 2 ORDER BY 1, 2 DESC
            """,
            (col,),
        )
        from orchestrator.rag.admin import citable, source_type

        out = []
        for r in cur.fetchall():
            meta = {"doc_id": r[0], "link": r[5], "origen": r[6], "source": r[14], "doc_path": r[15]}
            archivo = str(r[14] or r[15] or "")
            if archivo.startswith("/loaders/docs/"):
                archivo = "bc-pibot-db-main/docs/" + archivo.split("/loaders/docs/", 1)[1]
            cit = citable(meta)
            out.append({
                **source_type(meta), "archivo": archivo or None, "citable": cit["citable"], "motivo_no_cita": cit["motivo"],
                "doc_id": r[0], "archive_batch": r[1] or None, "docname": r[2] or r[0], "version": r[3],
                "topic": r[4], "link": r[5], "origen": r[6] or "manifest", "loaded_at": r[7], "loaded_by": r[8],
                "archived_at": r[9], "fragmentos": int(r[10]), "caracteres": int(r[11] or 0),
                "embedding_model": r[12], "veredicto": r[13],
            })
        return out


def document_detail(doc_id: str) -> Dict[str, Any]:
    """Ficha del documento: identificación, tipo de fuente, uso real en el bot y fragmentos más recuperados."""
    from orchestrator.rag.admin import document_usage

    docs = {d["doc_id"]: d for d in list_documents("prod")}
    doc = docs.get(doc_id)
    if not doc:
        raise RagAdminError(f"'{doc_id}' no está en producción.")
    try:
        uso = document_usage(doc_id)
    except Exception:  # noqa: BLE001
        uso = None
    archived = [d for d in list_documents("archive") if d["doc_id"] == doc_id]
    return {"documento": doc, "uso": uso, "versiones_archivadas": archived,
            "fragmentos": document_chunks(doc_id, "prod", limit=5)}


def document_chunks(doc_id: str, scope: str = "prod", limit: int = 20, offset: int = 0) -> Dict[str, Any]:
    names = collection_names()
    with _connect() as conn, conn.cursor() as cur:
        col = _collection_uuid(cur, names.get(scope, names["prod"]), create=False)
        if not col:
            return {"total": 0, "fragmentos": []}
        cur.execute("SELECT count(*) FROM langchain_pg_embedding WHERE collection_id = %s AND cmetadata->>'doc_id' = %s",
                    (col, doc_id))
        total = int(cur.fetchone()[0])
        cur.execute(
            "SELECT cmetadata->>'chunk_id', document FROM langchain_pg_embedding WHERE collection_id = %s "
            "AND cmetadata->>'doc_id' = %s ORDER BY cmetadata->>'chunk_id' LIMIT %s OFFSET %s",
            (col, doc_id, max(1, min(limit, 100)), max(0, offset)),
        )
        return {"total": total, "fragmentos": [{"chunk_id": a, "texto": b} for a, b in cur.fetchall()]}


def search(question: str, scopes: Sequence[str] = ("prod",), k: int = VALIDATION_TOP_K,
           query_vector: Optional[List[float]] = None) -> List[Dict[str, Any]]:
    """Búsqueda por similitud (distancia coseno, como el retriever del bot) en las colecciones pedidas."""
    names = collection_names()
    vec = _vec_literal(query_vector or embed_query(question))
    with _connect() as conn, conn.cursor() as cur:
        ids = {s: _collection_uuid(cur, names[s], create=False) for s in scopes}
        cols = [v for v in ids.values() if v]
        if not cols:
            return []
        cur.execute(
            "SELECT collection_id::text, cmetadata->>'doc_id', cmetadata->>'docname', cmetadata->>'chunk_id', document, "
            "1 - (embedding <=> %s::vector) AS score FROM langchain_pg_embedding WHERE collection_id::text = ANY(%s) "
            "ORDER BY embedding <=> %s::vector LIMIT %s",
            (vec, cols, vec, k),
        )
        by_uuid = {v: s for s, v in ids.items() if v}
        return [{"rank": i + 1, "scope": by_uuid.get(c), "doc_id": d, "docname": n or d, "chunk_id": ch,
                 "texto": (t or "")[:400], "score": round(float(s), 4)}
                for i, (c, d, n, ch, t, s) in enumerate(cur.fetchall())]


def pending_summary() -> Dict[str, Any]:
    """Para el checklist: documentos en producción y borradores pendientes."""
    try:
        prod = list_documents("prod")
        staging = list_documents("staging")
        return {"documentos": len(prod), "borradores": len(staging),
                "panel": [d["doc_id"] for d in prod if d.get("origen") == "panel"]}
    except Exception:  # noqa: BLE001
        return {}


# ── Flujo: vista previa, borrador, validación, publicación ─────────────

def preview(filename: str, data: bytes, meta: Dict[str, Any], actor: str = "sync") -> Dict[str, Any]:
    built = build_chunks(filename, data, meta, actor)
    clean = built["meta"]
    warnings: List[str] = []
    existing = {d["doc_id"]: d for d in list_documents("prod")}
    if clean["doc_id"] in existing:
        ex = existing[clean["doc_id"]]
        warnings.append(f"Ya existe '{clean['doc_id']}' en producción (versión {ex.get('version')}, "
                        f"{ex.get('fragmentos')} fragmentos): al publicar se reemplaza y la versión actual se archiva.")
    with _connect() as conn, conn.cursor() as cur:
        prod = _collection_uuid(cur, collection_names()["prod"], create=False)
        if prod:
            cur.execute("SELECT DISTINCT cmetadata->>'doc_id' FROM langchain_pg_embedding WHERE collection_id = %s "
                        "AND cmetadata->>'doc_hash' = %s", (prod, built["doc_hash"]))
            same = [r[0] for r in cur.fetchall()]
            if same:
                warnings.append(f"El mismo contenido ya está publicado como: {', '.join(same)}.")
    return {
        "meta": clean,
        "caracteres": len(built["text"]),
        "aceptados": len(built["accepted"]),
        "rechazados": built["rejected"][:50],
        "total_rechazados": len(built["rejected"]),
        "muestra": [c["text"][:500] for c in built["accepted"][:3]],
        "advertencias": warnings,
        "reemplaza": clean["doc_id"] in existing,
    }


def stage(filename: str, data: bytes, meta: Dict[str, Any], actor: str = "sync") -> Dict[str, Any]:
    """Prueba de espacio vectorial → embeddings con el modelo del bot → colección de borradores."""
    space = check_vector_space()
    if not space["ok"]:
        log_action(actor, "borrador", slugify(str(meta.get("doc_id") or meta.get("docname") or "")),
                   resultado="bloqueado", detalle={"espacio_vectorial": space})
        raise RagAdminError(space["detalle"])
    built = build_chunks(filename, data, meta, actor)
    if not built["accepted"]:
        raise RagAdminError("El documento no tiene fragmentos válidos para cargar.")
    clean = built["meta"]
    vectors = embed_texts([c["text"] for c in built["accepted"]])
    if space.get("dimensiones") and vectors and len(vectors[0]) != space["dimensiones"]:
        raise RagAdminError("Las dimensiones de los vectores nuevos no coinciden con la colección.")
    names = collection_names()
    with _connect() as conn, conn.cursor() as cur:
        staging = _collection_uuid(cur, names["staging"])
        cur.execute("DELETE FROM langchain_pg_embedding WHERE collection_id = %s AND cmetadata->>'doc_id' = %s",
                    (staging, clean["doc_id"]))
        for chunk, vec in zip(built["accepted"], vectors):
            cur.execute(
                "INSERT INTO langchain_pg_embedding (id, collection_id, embedding, document, cmetadata) "
                "VALUES (%s, %s, %s::vector, %s, %s)",
                (str(uuid.uuid4()), staging, _vec_literal(vec), chunk["text"], json.dumps(chunk["metadata"], ensure_ascii=False)),
            )
    report = validate(clean["doc_id"], built, space=space)
    _save_verdict(clean["doc_id"], report["veredicto"])
    log_action(actor, "borrador", clean["doc_id"], version=clean["version"], fragmentos=len(built["accepted"]),
               resultado=report["veredicto"], detalle={"validacion": report, "rechazados": len(built["rejected"])})
    return {"meta": clean, "fragmentos": len(built["accepted"]), "validacion": report}


def _save_verdict(doc_id: str, verdict: str) -> None:
    names = collection_names()
    with _connect() as conn, conn.cursor() as cur:
        staging = _collection_uuid(cur, names["staging"], create=False)
        if staging:
            cur.execute("UPDATE langchain_pg_embedding SET cmetadata = cmetadata || %s::jsonb "
                        "WHERE collection_id = %s AND cmetadata->>'doc_id' = %s",
                        (json.dumps({"validacion_veredicto": verdict}), staging, doc_id))


def _generate_questions(texts: Sequence[str], docname: str, n: int = 5) -> List[str]:
    """Preguntas que el documento debería responder (LLM). Sin LLM: frases iniciales de los fragmentos."""
    sample = "\n---\n".join(t[:700] for t in texts[:8])
    try:
        from orchestrator.classifier.hybrid import _client

        model = os.getenv("OPENAI_MODEL") or "gpt-4.1"
        resp = _client().chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": (
                    "Genera preguntas en español de Chile que un usuario de PIBot (asistente del Banco Central) haría "
                    "y que el documento responde directamente. Una pregunta por línea, sin numeración ni comentarios.")},
                {"role": "user", "content": f"Documento: {docname}\nFragmentos:\n{sample}\n\nGenera {n} preguntas."},
            ],
            timeout=30,
        )
        lines = [re.sub(r"^[\-\d\.\)\s]+", "", x).strip() for x in (resp.choices[0].message.content or "").splitlines()]
        qs = [x for x in lines if len(x) > 10][:n]
        if qs:
            return qs
    except Exception:  # noqa: BLE001
        logger.warning("[RAG_ADMIN] no se pudieron generar preguntas con el LLM", exc_info=True)
    return [t.split(".")[0][:160] for t in texts[:n] if t.strip()]


def _link_ok(url: str) -> Optional[bool]:
    if not url:
        return None
    try:
        import urllib.request

        req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "PIBot-panel/1.0"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status < 400
    except Exception:  # noqa: BLE001
        return False


def validate(doc_id: str, built: Optional[Dict[str, Any]] = None, *, space: Optional[Dict[str, Any]] = None,
             extra_questions: Optional[Sequence[str]] = None, scope: str = "staging") -> Dict[str, Any]:
    """Validación automática: contenido (determinista) + consultas metodológicas SÓLO contra la base vectorial."""
    checks: List[Dict[str, Any]] = []

    def add(key: str, nombre: str, estado: str, detalle: str) -> None:
        checks.append({"key": key, "nombre": nombre, "estado": estado, "detalle": detalle})

    chunks = document_chunks(doc_id, scope, limit=100)
    texts = [c["texto"] for c in chunks["fragmentos"]]
    meta = (built or {}).get("meta") or {}
    if not meta:
        docs = {d["doc_id"]: d for d in list_documents(scope)}
        d = docs.get(doc_id) or {}
        meta = {"docname": d.get("docname"), "link": d.get("link"), "version": d.get("version")}

    # 1) Contenido
    if built is not None:
        text = built["text"]
        ratio = _readable_ratio(text)
        add("legible", "Texto legible", "ok" if ratio >= 0.9 else "warn" if ratio >= 0.8 else "error",
            f"{ratio:.0%} de caracteres válidos.")
        add("idioma", "Idioma español", "ok" if _looks_spanish(text) else "warn",
            "El texto está en español." if _looks_spanish(text) else "No parece estar en español: revisa el archivo.")
        acc, rej = len(built["accepted"]), len(built["rejected"])
        add("fragmentos", "Fragmentos", "ok" if acc and rej <= acc * 0.3 else "warn" if acc else "error",
            f"{acc} aceptados, {rej} rechazados.")
    if space is not None:
        add("espacio", "Mismo espacio vectorial", "ok" if space["ok"] else "error", space["detalle"])
    add("metadatos", "Metadatos", "ok" if meta.get("docname") and _URL_RE.match(meta.get("link") or "") and meta.get("version")
        else "warn", "Nombre, enlace y versión completos." if meta.get("docname") and _URL_RE.match(meta.get("link") or "")
        else "Falta el nombre visible o el enlace oficial (el pie de fuentes del bot los usa).")
    link = _link_ok(meta.get("link") or "")
    if link is not None:
        add("enlace", "Enlace oficial responde", "ok" if link else "warn",
            "El enlace responde." if link else "El enlace no respondió (puede ser temporal o requerir red interna).")

    # 2) Consultas metodológicas contra la base vectorial
    questions = _generate_questions(texts, meta.get("docname") or doc_id) if texts else []
    questions += [q for q in (extra_questions or []) if q and q.strip()]
    combined_scopes = ("prod", "staging") if scope == "staging" else ("prod",)
    consultas = []
    hits_new = hits_before = 0
    for q in questions:
        qv = embed_query(q)
        combined = search(q, combined_scopes, VALIDATION_TOP_K, query_vector=qv)
        before = search(q, ("prod",), VALIDATION_TOP_K, query_vector=qv) if scope == "staging" else []
        pos = next((r["rank"] for r in combined if r["doc_id"] == doc_id and (scope != "staging" or r["scope"] == "staging")), None)
        best_before = before[0] if before else None
        hits_new += 1 if pos else 0
        hits_before += 1 if any(r["doc_id"] == doc_id for r in before) else 0
        consultas.append({
            "pregunta": q, "posicion": pos, "recuperado": bool(pos),
            "score": next((r["score"] for r in combined if r["rank"] == pos), None) if pos else None,
            "resultados": combined,
            "antes_top": ({"docname": best_before["docname"], "score": best_before["score"]} if best_before else None),
        })
    total = len(consultas)
    estado_q = "ok" if total and hits_new >= max(1, round(total * 0.8)) else "warn" if hits_new >= 2 else "error"
    add("consultas", "Consultas metodológicas (base vectorial)", estado_q,
        f"{hits_new} de {total} preguntas recuperan el documento entre los {VALIDATION_TOP_K} primeros fragmentos.")

    errors = any(c["estado"] == "error" for c in checks)
    warns = any(c["estado"] == "warn" for c in checks)
    veredicto = "no_publicar" if errors else "revisar" if warns else "listo"
    return {
        "veredicto": veredicto,
        "veredicto_texto": {"listo": "Listo para publicar", "revisar": "Revisar antes de publicar",
                            "no_publicar": "No publicar"}[veredicto],
        "checks": checks,
        "consultas": consultas,
        "resumen_consultas": {"con_documento": hits_new, "total": total,
                              "antes": hits_before if scope != "staging" else 0},
        "validado_en": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def _move(cur, doc_id: str, src: str, dst: str, extra_meta: Optional[Dict[str, Any]] = None,
          batch: Optional[str] = None) -> int:
    params: List[Any] = [dst, json.dumps(extra_meta or {}), src, doc_id]
    where = "collection_id = %s AND cmetadata->>'doc_id' = %s"
    if batch:
        where += " AND cmetadata->>'archive_batch' = %s"
        params.append(batch)
    cur.execute(f"UPDATE langchain_pg_embedding SET collection_id = %s, cmetadata = cmetadata || %s::jsonb WHERE {where}",
                params)
    return cur.rowcount


def _archive_meta(reason: str, actor: str) -> Dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    return {"archive_batch": now, "archived_at": now, "archived_by": actor, "archive_reason": reason}


def publish(doc_id: str, actor: str = "sync", force: bool = False) -> Dict[str, Any]:
    names = collection_names()
    docs = {d["doc_id"]: d for d in list_documents("staging")}
    draft = docs.get(doc_id)
    if not draft:
        raise RagAdminError(f"No hay borrador de '{doc_id}'.")
    if draft.get("veredicto") == "no_publicar":
        raise RagAdminError("La validación automática indicó 'No publicar'. Corrige el documento y vuelve a cargarlo.")
    if draft.get("veredicto") == "revisar" and not force:
        raise RagAdminError("La validación indicó 'Revisar': confirma la publicación para continuar.")
    with _connect() as conn, conn.cursor() as cur:
        prod = _collection_uuid(cur, names["prod"])
        staging = _collection_uuid(cur, names["staging"])
        archive = _collection_uuid(cur, names["archive"])
        archived = _move(cur, doc_id, prod, archive, _archive_meta("reemplazado", actor))
        meta = {"published_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "published_by": actor}
        published = _move(cur, doc_id, staging, prod, meta)
    confirm = validate(doc_id, scope="prod")
    log_action(actor, "publicar", doc_id, version=draft.get("version"), fragmentos=published,
               resultado=confirm["veredicto"], detalle={"archivados": archived, "confirmacion": confirm["resumen_consultas"]})
    return {"publicados": published, "archivados": archived, "confirmacion": confirm}


def discard(doc_id: str, actor: str = "sync") -> Dict[str, Any]:
    names = collection_names()
    with _connect() as conn, conn.cursor() as cur:
        staging = _collection_uuid(cur, names["staging"], create=False)
        cur.execute("DELETE FROM langchain_pg_embedding WHERE collection_id = %s AND cmetadata->>'doc_id' = %s",
                    (staging, doc_id))
        removed = cur.rowcount
    log_action(actor, "descartar", doc_id, fragmentos=removed)
    return {"descartados": removed}


def retire(doc_id: str, actor: str = "sync") -> Dict[str, Any]:
    names = collection_names()
    with _connect() as conn, conn.cursor() as cur:
        prod = _collection_uuid(cur, names["prod"])
        archive = _collection_uuid(cur, names["archive"])
        moved = _move(cur, doc_id, prod, archive, _archive_meta("retirado", actor))
    if not moved:
        raise RagAdminError(f"'{doc_id}' no está en producción.")
    log_action(actor, "retirar", doc_id, fragmentos=moved)
    return {"retirados": moved}


def restore(doc_id: str, batch: Optional[str] = None, actor: str = "sync") -> Dict[str, Any]:
    """Vuelve a producción la versión archivada (la más reciente o ``batch``); la actual pasa al archivo."""
    names = collection_names()
    versions = [d for d in list_documents("archive") if d["doc_id"] == doc_id]
    if not versions:
        raise RagAdminError(f"No hay versiones archivadas de '{doc_id}'.")
    target = next((v for v in versions if v["archive_batch"] == batch), None) if batch else versions[0]
    if not target:
        raise RagAdminError("Versión archivada no encontrada.")
    with _connect() as conn, conn.cursor() as cur:
        prod = _collection_uuid(cur, names["prod"])
        archive = _collection_uuid(cur, names["archive"])
        # La versión actual (si existe) se archiva con un lote nuevo antes de restaurar la elegida.
        archived = _move(cur, doc_id, prod, archive, _archive_meta("reemplazado_por_restauracion", actor))
        restored = _move(cur, doc_id, archive, prod, {"restored_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                                      "restored_by": actor}, batch=target["archive_batch"])
        cur.execute("UPDATE langchain_pg_embedding SET cmetadata = cmetadata - 'archive_batch' - 'archived_at' "
                    "- 'archived_by' - 'archive_reason' WHERE collection_id = %s AND cmetadata->>'doc_id' = %s",
                    (prod, doc_id))
    log_action(actor, "restaurar", doc_id, version=target.get("version"), fragmentos=restored,
               detalle={"archivados": archived, "lote": target["archive_batch"]})
    return {"restaurados": restored, "archivados": archived, "version": target.get("version")}


def export_document(doc_id: str, scope: str = "prod") -> Dict[str, Any]:
    """Texto reconstruido + entrada de manifest para versionar el documento en bc-pibot-db-main/docs."""
    data = document_chunks(doc_id, scope, limit=100000)
    docs = {d["doc_id"]: d for d in list_documents(scope)}
    d = docs.get(doc_id)
    if not d:
        raise RagAdminError(f"'{doc_id}' no existe en {scope}.")
    # Se quitan los traslapes aproximados: cada fragmento se agrega completo (el CLI vuelve a fragmentar).
    text = "\n\n".join(c["texto"] for c in data["fragmentos"])
    filename = f"{doc_id}_{(d.get('version') or 'v').replace('.', '')}.txt"
    manifest = {"id": doc_id, "path": filename, "topic": d.get("topic"), "version": d.get("version"),
                "tags": [], "docname": d.get("docname"), "link": d.get("link")}
    return {"filename": filename, "texto": text, "manifest_entry": manifest}
