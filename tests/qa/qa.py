#!/usr/bin/env python3
"""Ejecuta el grafo LangGraph y traza input/output por nodo.

Uso:
  ./qa.py "cual es el valor del imacec"
  ../.venv/bin/python qa.py "cual es el valor del imacec"
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Dict

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


LOG_PATH = Path(__file__).resolve().parent / "qa_trace.log"
GRAPH_NAME = "pibot_trace_graph"
API_CALL_NOTE = (
    "Este script usa build_graph (mismo flujo que Streamlit). "
    "La clasificaci\u00f3n llama al endpoint remoto en "
    "orchestrator/classifier/classifier_agent._classify_via_endpoint() "
    "(post_json a PREDICT_URL)."
)

NODE_DESCRIPTIONS = {
    "ingest": "Normaliza pregunta, carga contexto/memoria y construye estado base.",
    "classify": "Trae la clasificación cruda (ClassificationResult) desde la intent-api.",
    "intent": "Decide ruta (data/rag/fallback) según clasificación.",
    "router": "Normaliza entidades y confirma route_decision.",
    "data": "Consulta pipeline de datos/series según la intención.",
    "rag": "Resuelve con RAG/LLM para preguntas de metodología.",
    "fallback": "Respuesta genérica LLM cuando no hay ruta clara.",
    "memory": "Persiste estado final en memoria/checkpoints.",
}


def _setup_logger(*, mode: str = "w", echo_to_console: bool = False) -> logging.Logger:
    logger = logging.getLogger("qa_trace")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.handlers.clear()
    handler = logging.FileHandler(LOG_PATH, mode=mode, encoding="utf-8")
    formatter = logging.Formatter("%(asctime)s | %(message)s")
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    # Los nodos son la fuente autoritativa de trazabilidad: se enganchan al
    # mismo archivo ([ROUTER_NODE], [CLASSIFY_NODE], [DATA_NODE]).
    orchestrator_logger = logging.getLogger("orchestrator")
    orchestrator_logger.setLevel(logging.INFO)
    for existing in list(orchestrator_logger.handlers):
        if isinstance(existing, logging.FileHandler):
            orchestrator_logger.removeHandler(existing)
    orchestrator_logger.addHandler(handler)
    if echo_to_console:
        console_handler = logging.StreamHandler(sys.stdout)
        console_handler.setFormatter(formatter)
        logger.addHandler(console_handler)
    return logger


def _safe_json(data: Any) -> str:
    try:
        return json.dumps(data, ensure_ascii=False, default=str)
    except Exception:
        return str(data)


def _extract_classification_payload(classification: Any) -> Dict[str, Any]:
    if classification is None:
        return {}
    return {
        "intent": getattr(classification, "intent", None),
        "confidence": getattr(classification, "confidence", None),
        "entities": getattr(classification, "entities", None),
        "normalized": getattr(classification, "normalized", None),
        "macro": getattr(classification, "macro", None),
        "context": getattr(classification, "context", None),
        "calc_mode": getattr(classification, "calc_mode", None),
        "activity": getattr(classification, "activity", None),
        "region": getattr(classification, "region", None),
        "investment": getattr(classification, "investment", None),
        "req_form": getattr(classification, "req_form", None),
        "words": getattr(classification, "words", None),
        "slot_tags": getattr(classification, "slot_tags", None),
        "predict_raw": getattr(classification, "predict_raw", None),
    }


def _format_final_response(output: Any) -> str:
    if output is None:
        return ""
    text = str(output)
    text = text.replace("\\*", "*")
    text = re.sub(r"##CSV_DOWNLOAD_START.*?##CSV_DOWNLOAD_END", "", text, flags=re.DOTALL)
    followup_match = re.search(r"##FOLLOWUP_START(.*?)##FOLLOWUP_END", text, flags=re.DOTALL)
    if followup_match:
        block = followup_match.group(1)
        suggestions = []
        for row in block.splitlines():
            row = row.strip()
            if row.startswith("suggestion_") and "=" in row:
                _, val = row.split("=", 1)
                if val.strip():
                    suggestions.append(val.strip())
        replacement = ""
        if suggestions:
            replacement = "\n\nSugerencias:\n" + "\n".join(f"- {s}" for s in suggestions) + "\n"
        text = re.sub(r"##FOLLOWUP_START.*?##FOLLOWUP_END", replacement, text, flags=re.DOTALL)
    text = re.sub(r"([^\n])(\* _Miles de millones de pesos_)", r"\1\n\2", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def run_trace(
    question: str,
    *,
    log_mode: str = "w",
    echo_logs: bool = False,
    print_node_io: bool = True,
) -> str:
    from orchestrator.graph.agent_graph import build_graph  # noqa: E402

    logger = _setup_logger(mode=log_mode, echo_to_console=echo_logs)
    graph = build_graph()

    if log_mode == "a":
        logger.info("%s", "=" * 120)
        logger.info("TRACE_INTERACTIVE_START")

    state: Dict[str, Any] = {
        "question": question,
        "session_id": f"qa-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}",
    }
    cfg = {
        "configurable": {"thread_id": state["session_id"], "checkpoint_ns": "memory"},
    }

    if print_node_io:
        print(f"Grafo: {GRAPH_NAME}")
        print(f"Pregunta: {question}")
        print(API_CALL_NOTE)
    logger.info("Grafo: %s", GRAPH_NAME)
    logger.info("Pregunta: %s", question)
    logger.info("%s", API_CALL_NOTE)

    current_state: Dict[str, Any] = dict(state)

    for event in graph.stream(state, config=cfg, stream_mode="updates"):
        if not isinstance(event, dict):
            continue
        for node_name, delta in event.items():
            description = NODE_DESCRIPTIONS.get(node_name, "Nodo del grafo")
            input_snapshot = dict(current_state)

            if print_node_io:
                print(f"\n[NODO] {node_name} :: {description}")
                print("INPUT:", _safe_json(input_snapshot))
                print("OUTPUT:", _safe_json(delta))

            logger.info("NODO=%s | %s", node_name, description)
            logger.info("INPUT=%s", _safe_json(input_snapshot))
            logger.info("OUTPUT=%s", _safe_json(delta))

            if node_name == "intent":
                decision = None
                if isinstance(delta, dict):
                    decision = delta.get("route_decision")
                if decision is None:
                    decision = current_state.get("route_decision")
                logger.info("DECISION: decide la ruta de clasificacion")
                logger.info("ROUTE_DECISION (intent)=%s", decision)
                if print_node_io:
                    print("ROUTE_DECISION (intent):", decision)

            if node_name == "router":
                decision = None
                if isinstance(delta, dict):
                    decision = delta.get("route_decision")
                if decision is None:
                    decision = current_state.get("route_decision")
                logger.info("DECISION: confirma ruta del grafo")
                logger.info("ROUTE_DECISION (router)=%s", decision)
                if print_node_io:
                    print("ROUTE_DECISION (router):", decision)
                next_step = {"data": "data", "rag": "rag", "calendar": "rag"}.get(decision, "fallback")
                logger.info("NEXT_NODE=%s", next_step)
                if print_node_io:
                    print("NEXT_NODE:", next_step)

            if node_name == "memory":
                final_output = None
                if isinstance(delta, dict):
                    final_output = delta.get("output")
                if final_output is None:
                    final_output = current_state.get("output")
                logger.info("DECISION: respuesta final almacenada en memory")
                logger.info("RESPUESTA_FINAL=%s", _safe_json(final_output))

            if node_name == "classify":
                classification = None
                if isinstance(delta, dict):
                    classification = delta.get("classification")
                if classification is None:
                    classification = current_state.get("classification")
                payload = _extract_classification_payload(classification)
                logger.info("CLASSIFICATION_FIELDS=%s", _safe_json(payload))

            # La trazabilidad del nodo DATA la escribe el propio nodo con el
            # prefijo [DATA_NODE] (entidades post-reglas con applied_rules,
            # cuadro elegido, serie objetivo) — ver _setup_logger.

            if isinstance(delta, dict):
                current_state.update(delta)

    final_output = current_state.get("output")
    formatted_output = _format_final_response(final_output)
    if print_node_io:
        print(f"\nLog generado en: {LOG_PATH}")
    logger.info("Log generado en: %s", LOG_PATH)
    logger.info("RESPUESTA_FINAL_FORMATTED=\n%s", formatted_output)
    if log_mode == "a":
        logger.info("TRACE_INTERACTIVE_END")
    return formatted_output


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Traza LangGraph por nodo (QA)")
    parser.add_argument("question", nargs="?", default="cual es el valor del imacec")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    run_trace(args.question)


if __name__ == "__main__":
    main()
