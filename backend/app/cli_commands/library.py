"""`mucaro` commands: Conversations, answer runs, sources and OCR.

Moved verbatim from backend/app/cli.py, which re-exports every name here. Names tests patch on cli are read as _cli.<name>."""
from __future__ import annotations

import argparse
from pathlib import Path

from .. import cli as _cli
from ..cli import (
    MucaroCLIError,
    emit_error,
    emit_payload,
)
from ..config import Settings
from ..conversations import (
    append_answer_turn,
    build_conversation_context,
    create_conversation,
    delete_conversation,
    get_conversation,
    list_conversations,
    rename_conversation,
)
from ..db import get_payload, list_payloads
from ..ingestion import delete_source, get_index_status, get_sources, ingest_web_snapshot, reindex_sources
from ..ocr_analysis import OCRAnalysisError
from ..ocr_calibration import OCRCalibrationError, evaluate_ocr_calibration_files
from ..ocr_pdf import PDFOCRAnalysisError
from ..ocr_structure import OCRStructureError, reconstruct_ocr_report
from ..services import answer_question
from ..terminal_context_status import build_terminal_context_status
from ..work_runs import RunError


def run_sources_ingest_web_snapshot(args: argparse.Namespace, cfg: Settings) -> int:
    path = Path(args.snapshot_path)
    if not path.is_absolute():
        path = cfg.project_root / path
    try:
        result = ingest_web_snapshot(path, cfg)
    except FileNotFoundError as exc:
        emit_error("ERROR_WEB_SNAPSHOT_NOT_FOUND", str(exc), args.format)
        return 2
    emit_payload(result, args.format)
    return 0 if not str(result.get("status", "")).startswith("ERROR_") else 2


def run_ocr_analyze(args: argparse.Namespace, cfg: Settings) -> int:
    path = Path(args.image_path)
    if not path.is_absolute():
        path = cfg.project_root / path
    try:
        if path.suffix.lower() == ".pdf":
            result = _cli.analyze_pdf_ocr(
                path,
                cfg=cfg,
                language=args.language,
                layout_mode=args.layout,
                dpi=args.dpi,
                tesseract_path=args.tesseract_path,
                render_timeout_seconds=max(args.timeout_seconds, 30),
                ocr_timeout_seconds=args.timeout_seconds,
            )
        else:
            result = _cli.analyze_image_ocr(
                path,
                cfg=cfg,
                language=args.language,
                layout_mode=args.layout,
                tesseract_path=args.tesseract_path,
                timeout_seconds=args.timeout_seconds,
            )
    except (OCRAnalysisError, PDFOCRAnalysisError) as exc:
        emit_error(exc.status, exc.detail, args.format)
        return 2
    emit_payload(result, args.format)
    return 0 if not str(result.get("status", "")).startswith("ERROR_") else 2


def run_ocr_structure(args: argparse.Namespace, cfg: Settings) -> int:
    path = Path(args.report_path)
    if not path.is_absolute():
        path = cfg.project_root / path
    try:
        result = reconstruct_ocr_report(path, kind=args.kind, cfg=cfg)
    except OCRStructureError as exc:
        emit_error(exc.status, exc.detail, args.format)
        return 2
    emit_payload(result, args.format)
    return 0 if result.get("status") != "OCR_STRUCTURE_UNRESOLVED" else 2


def run_ocr_calibrate(args: argparse.Namespace, cfg: Settings) -> int:
    report_path = Path(args.report_path)
    gold_path = Path(args.gold_path)
    if not report_path.is_absolute():
        report_path = cfg.project_root / report_path
    if not gold_path.is_absolute():
        gold_path = cfg.project_root / gold_path
    try:
        result = evaluate_ocr_calibration_files(
            report_path,
            gold_path,
            low_threshold=args.low_threshold,
            high_threshold=args.high_threshold,
        )
    except OCRCalibrationError as exc:
        emit_error(exc.status, exc.detail, args.format)
        return 2
    emit_payload(result, args.format)
    return 0


def run_sources_list(args: argparse.Namespace, cfg: Settings) -> int:
    result = {"status": "SOURCES_OK", "sources": get_sources(cfg), "index": get_index_status(cfg)}
    emit_payload(result, args.format)
    return 0


def run_sources_reindex(args: argparse.Namespace, cfg: Settings) -> int:
    result = reindex_sources(cfg)
    emit_payload(result, args.format)
    return 0 if result.get("status") == "REINDEX_OK" else 2


def run_sources_delete(args: argparse.Namespace, cfg: Settings) -> int:
    result = delete_source(args.source_id, cfg)
    emit_payload(result, args.format)
    return 0 if result.get("status") == "SOURCE_DELETE_OK" else 2


def run_conversations_list(args: argparse.Namespace, cfg: Settings) -> int:
    result = {"status": "CONVERSATIONS_OK", "conversations": list_conversations(cfg)}
    emit_payload(result, args.format)
    return 0


def run_conversations_create(args: argparse.Namespace, cfg: Settings) -> int:
    result = create_conversation(args.title, cfg)
    emit_payload(result, args.format)
    return 0


def run_conversations_show(args: argparse.Namespace, cfg: Settings) -> int:
    conversation = get_conversation(args.conversation_id, cfg)
    if conversation is None:
        emit_payload({"status": "ERROR_CONVERSATION_NOT_FOUND", "conversation_id": args.conversation_id}, args.format)
        return 2
    emit_payload(conversation, args.format)
    return 0


def run_conversations_rename(args: argparse.Namespace, cfg: Settings) -> int:
    try:
        result = rename_conversation(args.conversation_id, " ".join(args.title), cfg)
    except KeyError:
        emit_payload({"status": "ERROR_CONVERSATION_NOT_FOUND", "conversation_id": args.conversation_id}, args.format)
        return 2
    except ValueError as exc:
        raise MucaroCLIError(str(exc), "Conversation title is required.") from exc
    emit_payload(result, args.format)
    return 0


def run_conversations_delete(args: argparse.Namespace, cfg: Settings) -> int:
    result = delete_conversation(args.conversation_id, cfg)
    emit_payload(result, args.format)
    return 0 if result.get("status") == "CONVERSATION_DELETE_OK" else 2


def run_conversations_ask(args: argparse.Namespace, cfg: Settings) -> int:
    conversation = get_conversation(args.conversation_id, cfg)
    if conversation is None:
        emit_payload({"status": "ERROR_CONVERSATION_NOT_FOUND", "conversation_id": args.conversation_id}, args.format)
        return 2
    answer = answer_question(
        " ".join(args.query),
        top_k=args.top_k,
        retrieval_strategy=args.strategy,
        model_provider=args.provider,
        model_name=args.model,
        allow_mock_fallback=args.allow_mock_fallback,
        allow_live=args.allow_live,
        require_offline=args.require_offline,
        conversation_context=build_conversation_context(conversation),
        cfg=cfg,
    )
    updated = append_answer_turn(args.conversation_id, " ".join(args.query), answer, cfg)
    emit_payload({"status": "CONVERSATION_ASK_OK", "answer": answer, "conversation": updated}, args.format)
    if answer.get("status", "").startswith("ERROR_"):
        return 2
    return 0 if answer.get("citation_status") == "CITATION_OK" else 3


def run_runs_list(args: argparse.Namespace, cfg: Settings) -> int:
    result = {"status": "RUNS_OK", "runs": list_payloads("runs", cfg.sqlite_path)}
    emit_payload(result, args.format)
    return 0


def run_runs_summary(args: argparse.Namespace, cfg: Settings) -> int:
    rows = list_payloads("runs", cfg.sqlite_path)
    citation_ok = sum(1 for run in rows if run.get("citation_status") == "CITATION_OK")
    by_strategy: dict[str, int] = {}
    for run in rows:
        strategy = str(run.get("retrieval_strategy") or "unknown")
        by_strategy[strategy] = by_strategy.get(strategy, 0) + 1
    result = {
        "status": "RUN_HISTORY_OK",
        "run_count": len(rows),
        "citation_ok": citation_ok,
        "citation_error": len(rows) - citation_ok,
        "by_retrieval_strategy": by_strategy,
        "latest_run_id": rows[-1].get("run_id") if rows else None,
    }
    emit_payload(result, args.format)
    return 0


def run_runs_show(args: argparse.Namespace, cfg: Settings) -> int:
    run = get_payload("runs", "run_id", args.run_id, cfg.sqlite_path)
    if run is not None:
        emit_payload(run, args.format)
        return 0
    emit_payload({"status": "ERROR_RUN_NOT_FOUND", "run_id": args.run_id}, args.format)
    return 2


def run_runs_context(args: argparse.Namespace, cfg: Settings) -> int:
    try:
        run = _cli.get_run(args.run_id, cfg)
    except RunError as exc:
        emit_error(exc.status, exc.detail, args.format)
        return 2
    report = build_terminal_context_status(run)
    if args.format == "text":
        print(report["display"])
    else:
        emit_payload(report, args.format)
    return 0
