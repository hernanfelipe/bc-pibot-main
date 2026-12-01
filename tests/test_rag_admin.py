"""PLAN_RAG_SYNC: administración de documentos RAG (funciones puras; el flujo con BD se prueba en E2E)."""
import io

import pytest

from orchestrator.rag import admin as da

_TEXT = ("El IMACEC se revisa periódicamente de acuerdo con la Política de revisiones del Banco Central. "
         "Las cifras mensuales se concilian con las Cuentas Nacionales trimestrales y pueden cambiar. ") * 40


def test_chunking_matches_cli_parameters():
    chunks = da.chunk_text(_TEXT)
    assert da.CHUNK_SIZE == 900 and da.CHUNK_OVERLAP == 120 and da.MIN_CHARS == 120
    assert all(len(c) <= 900 for c in chunks) and len(chunks) > 3


def test_build_chunks_metadata_schema_and_rejections():
    data = (_TEXT + "\n\ncorto\n\n").encode("utf-8")
    out = da.build_chunks("politica.txt", data, {"docname": "Política de revisiones", "link": "https://x.cl/doc.pdf",
                                                 "version": "2026.11", "tags": "imacec, revisiones"}, actor="qa")
    assert out["meta"]["doc_id"] == "politica_de_revisiones"
    meta = out["accepted"][0]["metadata"]
    for key in ("doc_id", "doc_version", "doc_hash", "chunk_id", "topic", "tags", "language", "source",
                "char_count", "checksum", "docname", "link", "embedding_model", "origen", "loaded_by"):
        assert key in meta
    assert meta["origen"] == "panel" and meta["tags"] == ["imacec", "revisiones"] and meta["loaded_by"] == "qa"
    assert meta["chunk_id"] == "politica_de_revisiones-0000"
    assert all(r["motivo"] for r in out["rejected"])


def test_invalid_doc_id_and_format():
    with pytest.raises(da.RagAdminError):
        da.build_chunks("a.txt", b"x" * 500, {"doc_id": "!", "docname": ""})
    with pytest.raises(da.RagAdminError):
        da.extract_text("a.xls", b"data")


def test_upload_size_limit(monkeypatch):
    monkeypatch.setattr(da, "MAX_UPLOAD_MB", 0.0001)
    with pytest.raises(da.RagAdminError):
        da.extract_text("a.txt", b"x" * 1000)


def test_docx_extraction():
    docx = pytest.importorskip("docx")
    d = docx.Document()
    d.add_paragraph("Primer párrafo del documento metodológico.")
    buf = io.BytesIO()
    d.save(buf)
    assert "Primer párrafo" in da.extract_text("m.docx", buf.getvalue())


def test_collections_and_slug(monkeypatch):
    monkeypatch.setenv("RAG_PGVECTOR_COLLECTION", "methodology")
    assert da.collection_names() == {"prod": "methodology", "staging": "methodology_staging",
                                     "archive": "methodology_archive"}
    assert da.slugify("Política de Revisiones 2026") == "politica_de_revisiones_2026"


def test_spanish_and_readability_heuristics():
    assert da._looks_spanish(_TEXT)
    assert not da._looks_spanish("The quick brown fox jumps over the lazy dog. " * 50)
    assert da._readable_ratio("texto normal, con puntuación.") > 0.95
    assert da._readable_ratio("\x00\x01\x02\x03abc") < 0.85


def test_cosine():
    assert da._cosine([1, 0], [1, 0]) == pytest.approx(1.0)
    assert da._cosine([1, 0], [0, 1]) == pytest.approx(0.0)
