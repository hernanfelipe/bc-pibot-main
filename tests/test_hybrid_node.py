"""Nodo hybrid: multiserie secuencial, datos + metodología en paralelo, análisis y aclaración."""
import json
from types import SimpleNamespace

from orchestrator.classifier.hybrid import HybridResult
from orchestrator.classifier.hybrid import classification_for_series, series_label
from orchestrator.graph.nodes import hybrid as hy


def S(ind, **kw):
    base = {"indicador": ind, "actividad": None, "region": None, "componente": None, "frecuencia": None,
            "periodo": None, "medida": None, "referencia_sesion": False}
    base.update(kw)
    return base


class Writer:
    def __init__(self):
        self.chunks = []

    def __call__(self, payload):
        if "stream_chunks" in payload:
            self.chunks.append(payload["stream_chunks"])


def _indicator(cls):
    norm = (cls.predict_raw or {}).get("interpretation", {}).get("entities_normalized") or {}
    ind = norm.get("indicator")
    return (ind[0] if isinstance(ind, list) else ind) or ""


def test_classification_per_series_uses_existing_normalizer():
    cls = classification_for_series("últimos valores del IMACEC y el PIB", S("imacec", frecuencia="M"))
    assert _indicator(cls) == "imacec"
    cls = classification_for_series("PIB de Valparaíso", S("pib", region="Valparaíso"))
    assert _indicator(cls) == "pib"
    assert series_label(S("pib", region="Valparaíso")) == "PIB — Valparaíso"


def test_data_multi_runs_data_node_once_per_series_in_order(monkeypatch):
    # Camino secuencial de respaldo (cuando la fusión consolidada no aplica)
    monkeypatch.setattr(hy, "run_consolidated", lambda *a, **k: None)
    seen = []

    def data_node(state, writer=None):
        seen.append(_indicator(state["classification"]))
        writer({"stream_chunks": f"dato {len(seen)}"})
        return {"output": f"dato {len(seen)}", "workspace": {"cuadro_file": f"c{len(seen)}.json", "indicator": seen[-1]}}

    state = {"question": "últimos valores del IMACEC y el PIB", "hybrid": {
        "result": HybridResult(datos=1).to_dict(),
        "route": {"decision": "hybrid", "sub": "data_multi", "series": [S("imacec"), S("pib")]}}}
    w = Writer()
    out = hy.make_hybrid_node(data_node)(state, writer=w)
    assert seen == ["imacec", "pib"]
    assert "**IMACEC**" in out["output"] and "**PIB**" in out["output"]
    assert out["output"].index("IMACEC") < out["output"].index("PIB")
    assert out["workspace"]["cuadro_file"] == "c2.json" and len(out["workspace"]["multi_series"]) == 2
    assert out["route_decision"] == "hybrid"


def test_data_rag_injects_methodology_retrieved_in_parallel():
    docs = [SimpleNamespace(page_content="El PIB se calcula por el enfoque de la producción. " * 40,
                            metadata={"docname": "Cuentas Nacionales", "link": "https://bcentral.cl/doc"})] * 3
    retriever = SimpleNamespace(invoke=lambda payload: docs)
    captured = {}

    def data_node(state, writer=None):
        extra = state["_hybrid_extra"]
        captured["extra"] = extra() if callable(extra) else extra
        return {"output": "El PIB creció 1,1%."}

    state = {"question": "¿cuánto creció el PIB y cómo se calcula?", "hybrid": {
        "result": HybridResult(datos=1, metodologia=1).to_dict(),
        "route": {"decision": "hybrid", "sub": "data_rag", "series": [S("pib")]}}}
    out = hy.make_hybrid_node(data_node, SimpleNamespace(_retriever=retriever))(state, writer=Writer())
    assert "CONTEXTO METODOLÓGICO" in captured["extra"] and "Cómo se calcula" in captured["extra"]
    assert out["output"].startswith("El PIB creció 1,1%.")


def test_data_rag_without_evidence_says_so():
    extra = hy.rag_extra_system({"context": "", "sources": [], "sufficient": False})
    assert "no se encontró documentación" in extra


def test_clarify_asks_for_missing_and_proposes_question():
    state = {"question": "dame el dato", "hybrid": {
        "result": HybridResult(informacion_insuficiente=1, faltantes=["indicador", "período"],
                               pregunta_reformulada="¿Cuál fue el último IMACEC?").to_dict(),
        "route": {"decision": "hybrid", "sub": "clarify"}}}
    w = Writer()
    out = hy.make_hybrid_node(lambda *a, **k: {})(state, writer=w)
    assert "qué indicador" in out["output"] and "¿Cuál fue el último IMACEC?" in out["output"]
    assert w.chunks == [out["output"]]


def test_analysis_context_comes_from_code_not_tools():
    obs = {"cuadro_name": "IMACEC", "source_url": "https://si3.bcentral.cl/x", "series": [{
        "series_id": "S1", "short_title": "IMACEC",
        "data": {"M": {"records": [{"period": f"2025-{m:02d}", "value": 100 + m, "yoy_pct": 1.0 + m / 10, "pct": 0.1}
                                    for m in range(1, 13)]}}}]}
    ctx = hy.build_analysis_context(obs, ["S1"])
    block = ctx["series"][0]
    assert block["series_id"] == "S1" and len(block["registros"]) == 12
    assert block["estadisticas"]["last_period"] == "2025-12"


def test_analysis_streams_without_tools():
    captured = {}

    def create(**kwargs):
        captured.update(kwargs)
        return iter([SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="Tendencia al alza."))])])

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    w = Writer()
    text = hy._stream_analysis("analiza", [], {"series": []}, "alta", w, client=client)
    assert text == "Tendencia al alza." and "tools" not in captured and captured["reasoning_effort"] == "high"
    assert any(m["content"].startswith("CIFRAS OFICIALES:") for m in captured["messages"])


def test_each_section_is_scoped_to_its_series(monkeypatch):
    monkeypatch.setattr(hy, "run_consolidated", lambda *a, **k: None)
    extras = []

    questions = []

    def data_node(state, writer=None):
        extras.append(state["_hybrid_extra"]())
        questions.append(state["question"])
        return {"output": "x"}

    state = {"question": "últimos valores del IMACEC y el PIB", "hybrid": {
        "result": HybridResult(datos=1).to_dict(),
        "route": {"decision": "hybrid", "sub": "data_multi", "series": [S("imacec"), S("pib")]}}}
    hy.make_hybrid_node(data_node)(state, writer=Writer())
    assert "SÓLO sobre «IMACEC»" in extras[0] and "«PIB»" in extras[0] and "NO las menciones" in extras[0]
    assert "SÓLO sobre «PIB»" in extras[1]
    assert questions[0].endswith("(En esta parte responde sólo sobre IMACEC.)")


def test_analysis_records_have_rounded_percent_strings():
    rec = hy._fmt_record({"period": "2026-09", "value": 109.76521, "yoy_pct": -0.0621377, "pct": "0.4567%"})
    assert rec == {"period": "2026-09", "value": 109.77, "yoy_pct": "-0.1%", "pct": "0.5%"}


def test_clarify_does_not_echo_the_same_question():
    text = hy.build_clarification(HybridResult(informacion_insuficiente=1, pregunta_reformulada="Dame el dato."),
                                  "dame el dato")
    assert "¿Quieres decir" not in text and "Por ejemplo" in text
