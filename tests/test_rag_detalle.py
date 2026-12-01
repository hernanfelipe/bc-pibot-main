"""PLAN_RAG_DETALLE: tipos de fuente, cita por respaldo de la respuesta y traza RAG."""
from types import SimpleNamespace

import pytest

from orchestrator.rag import admin as rt


@pytest.mark.parametrize("meta,tipo", [
    ({"doc_id": "cder2018", "link": "https://www.bcentral.cl/x/CompilacionReferencia2018.pdf/abc"}, "pdf"),
    ({"doc_id": "cuentas_ref18", "link": "https://www.bcentral.cl/documents/x.pdf.pdf/178a"}, "pdf"),
    ({"doc_id": "glosario_bcch", "link": "https://si3.bcentral.cl/estadisticas/Principal1/index.html"}, "web"),
    ({"doc_id": "efecto_calendario_blog", "link": "https://www.bcentral.cl/web/banco-central/w/blog/x"}, "web"),
    ({"doc_id": "doc_base", "doc_path": "/loaders/docs/doc_base.xlsxdic"}, "faq"),
    ({"doc_id": "nuevo", "link": "https://x.cl/a.pdf", "origen": "panel"}, "panel"),
])
def test_source_type(meta, tipo):
    assert rt.source_type(meta)["tipo"] == tipo


def test_citable_rules():
    assert rt.citable({"doc_id": "doc_base"})["citable"] is False
    assert rt.citable({"doc_id": "imacec_metodologia", "link": "https://x.cl/a.pdf"})["citable"] is False
    assert rt.citable({"doc_id": "cuentas_ref18", "link": "https://x.cl/a.pdf"})["citable"] is True


def _doc(doc_id, link, text, chunk):
    return SimpleNamespace(id=None, page_content=text, metadata={"doc_id": doc_id, "docname": doc_id, "link": link,
                                                                 "chunk_id": chunk})


def test_cites_document_that_supports_answer_not_first_retrieved(monkeypatch):
    from orchestrator.rag import admin as doc_admin

    docs = [
        _doc("doc_base", "", "faq", "fila 1"),                      # 1º recuperado, sin enlace
        _doc("cder2018", "https://x.cl/cder.pdf", "cder", "c-1"),     # 2º, respalda poco
        _doc("cuentas_ref18", "https://x.cl/cn.pdf", "cn", "n-1"),    # 3º, respalda más
    ]
    vecs = {"faq": [1.0, 0.0, 0.0], "cder": [0.0, 1.0, 0.0], "cn": [0.6, 0.0, 0.8]}
    monkeypatch.setattr(rt, "_vectors_for", lambda items: [vecs[it["text"]] for it in items])
    # pregunta ≈ todos; respuesta ≈ cn y faq
    monkeypatch.setattr(doc_admin, "embed_texts", lambda texts: [[0.5, 0.5, 0.5], [0.7, 0.0, 0.7]])
    trace = rt.build_trace("¿qué es?", "respuesta", docs, log=False)
    assert [c["doc_id"] for c in trace["citas"]] == ["cuentas_ref18"]
    by_id = {r["doc_id"]: r for r in trace["recuperados"]}
    assert by_id["doc_base"]["citado"] is False and by_id["doc_base"]["motivo_no_cita"] == "sin enlace público"
    assert by_id["cder2018"]["motivo_no_cita"] == "respalda menos la respuesta que los citados"
    assert trace["respaldo_principal"]["docname"] in ("doc_base", "cuentas_ref18")
    assert rt.footer_sources(trace) == [{"docname": "cuentas_ref18", "link": "https://x.cl/cn.pdf"}]


def test_one_citation_per_document_and_max(monkeypatch):
    from orchestrator.rag import admin as doc_admin

    docs = [_doc("a", "https://a.cl/a.pdf", "a1", "a-1"), _doc("a", "https://a.cl/a.pdf", "a2", "a-2"),
            _doc("b", "https://b.cl/b.pdf", "b1", "b-1"), _doc("c", "https://c.cl/c.pdf", "c1", "c-1")]
    monkeypatch.setattr(rt, "_vectors_for", lambda items: [[1.0, 0.0]] * len(items))
    monkeypatch.setattr(doc_admin, "embed_texts", lambda texts: [[1.0, 0.0], [1.0, 0.0]])
    monkeypatch.setattr(rt, "MAX_CITES", 2)
    trace = rt.build_trace("q", "a", docs, log=False)
    assert [c["doc_id"] for c in trace["citas"]] == ["a", "b"]
    assert {r["motivo_no_cita"] for r in trace["recuperados"] if not r["citado"]} >= {"mismo documento ya citado"}


def test_trace_never_raises_when_embeddings_fail(monkeypatch):
    from orchestrator.rag import admin as doc_admin

    monkeypatch.setattr(rt, "_vectors_for", lambda items: [None] * len(items))

    def boom(texts):
        raise RuntimeError("sin red")

    monkeypatch.setattr(doc_admin, "embed_texts", boom)
    assert rt.build_trace("q", "a", [_doc("a", "", "x", "1")], log=False) is None


def test_log_failure_does_not_block(monkeypatch):
    from orchestrator.rag import admin as doc_admin

    def no_db():
        raise RuntimeError("Postgres caído")

    monkeypatch.setattr(doc_admin, "_connect", no_db)
    rt._log_trace("q", "s", "rag", [{"doc_id": "a", "rank": 1}])   # no lanza


def test_flag_disables(monkeypatch):
    monkeypatch.setenv("RAG_CITE_BY_SUPPORT", "0")
    assert rt.enabled() is False
