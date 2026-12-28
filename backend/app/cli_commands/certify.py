"""`mucaro` commands: Certification, capability, contract and evaluation commands.

Moved verbatim from backend/app/cli.py, which re-exports every name here. Names tests patch on cli are read as _cli.<name>."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from .. import cli as _cli
from ..answer_trace_eval import (
    ANSWER_TRACE_EVAL_OK,
    ANSWER_TRACE_QUALITY_OK,
    ANSWER_TRACE_QUALITY_PROFILE,
    DEFAULT_ANSWER_TRACE_FIXTURE,
    build_answer_trace_eval_report,
    build_answer_trace_quality_certification,
)
from ..capability_contracts import (
    build_capability_contract_report,
    validate_coding_output_file,
    validate_execution_lineage_file,
    validate_gis_report_file,
    validate_ocr_report_file,
    validate_retrieval_output_file,
    validate_web_snapshot_file,
)
from ..cli import (
    MucaroCLIError,
    emit_payload,
)
from ..config import Settings
from ..contracts import contract_errors, list_contracts
from ..gis_eval import (
    DEFAULT_GIS_EVAL_FIXTURE,
    GIS_EVAL_OK,
    GIS_QUALITY_OK,
    GIS_QUALITY_PROFILE,
    build_gis_eval_report,
    build_gis_quality_certification,
)
from ..operator_workflow_certification import (
    OPERATOR_WORKFLOW_OK,
    OPERATOR_WORKFLOW_PROFILE,
    build_operator_workflow_certification,
)
from ..retrieval_eval import build_retrieval_eval_report
from ..retrieval_quality_certification import (
    RETRIEVAL_QUALITY_OK,
    RETRIEVAL_QUALITY_PROFILE,
    build_retrieval_quality_certification,
)
from .release import (
    build_github_actions_diagnostic_status,
)


def run_eval_retrieval(args: argparse.Namespace, cfg: Settings) -> int:
    del cfg
    report = build_retrieval_eval_report(
        fixture_path=args.fixture,
        top_k=args.top_k,
        min_hybrid_recall=args.min_hybrid_recall,
        min_no_context_accuracy=args.min_no_context_accuracy,
        min_semantic_recall=args.min_semantic_recall,
        min_semantic_no_context=args.min_semantic_no_context,
        min_hybrid_precision=args.min_hybrid_precision,
        min_semantic_precision=args.min_semantic_precision,
        min_expected_binding_recall=args.min_expected_binding_recall,
        min_multi_binding_full_hit=args.min_multi_binding_full_hit,
        min_distractor_free_rate=args.min_distractor_free_rate,
        min_category_recall=args.min_category_recall,
        min_category_binding_recall=args.min_category_binding_recall,
        min_source_formats=args.min_source_formats,
    )
    emit_payload(report, args.format)
    return 0 if report["status"] == "RETRIEVAL_EVAL_OK" else 2


def run_certify_status(args: argparse.Namespace, cfg: Settings) -> int:
    report = _cli.build_certification_status(
        cfg,
        include_github=args.include_github,
        github_workflow=args.github_workflow,
    )
    emit_payload(report, args.format)
    if report["status"] == "CERTIFICATION_FAIL":
        return 2
    if args.strict and report["status"] != "CERTIFICATION_READY":
        return 2
    return 0


def run_certify_github_actions(args: argparse.Namespace, cfg: Settings) -> int:
    report = build_github_actions_diagnostic_status(
        cfg,
        workflow_name=args.workflow,
        probe_workflow_name=args.probe_workflow,
    )
    emit_payload(report, args.format)
    if report["status"] == "GITHUB_ACTIONS_DIAGNOSTIC_FAIL":
        return 2
    if args.strict and report["status"] != "GITHUB_ACTIONS_DIAGNOSTIC_OK":
        return 2
    return 0


def run_certify_retrieval_quality(args: argparse.Namespace, cfg: Settings) -> int:
    command = ["mucaro", "certify", "retrieval-quality"]
    if args.profile != RETRIEVAL_QUALITY_PROFILE:
        command.extend(["--profile", args.profile])
    if args.top_k != 5:
        command.extend(["--top-k", str(args.top_k)])
    report = build_retrieval_quality_certification(
        cfg.project_root,
        profile=args.profile,
        top_k=args.top_k,
        command=command,
    )
    emit_payload(report, args.format)
    return 0 if report["status"] == RETRIEVAL_QUALITY_OK else 2


def run_eval_answer_trace(args: argparse.Namespace, cfg: Settings) -> int:
    report = build_answer_trace_eval_report(
        fixture_path=args.fixture,
        min_case_pass_rate=args.min_case_pass_rate,
        require_negative_cases=not args.allow_no_negative_cases,
    )
    emit_payload(report, args.format)
    return 0 if report["status"] == ANSWER_TRACE_EVAL_OK else 2


def run_eval_gis(args: argparse.Namespace, cfg: Settings) -> int:
    del cfg
    report = build_gis_eval_report(fixture_path=args.fixture)
    emit_payload(report, args.format)
    return 0 if report["status"] == GIS_EVAL_OK else 2


def run_certify_gis_quality(args: argparse.Namespace, cfg: Settings) -> int:
    command = ["mucaro", "certify", "gis-quality"]
    if args.profile != GIS_QUALITY_PROFILE:
        command.extend(["--profile", args.profile])
    if args.fixture != DEFAULT_GIS_EVAL_FIXTURE:
        command.extend(["--fixture", str(args.fixture)])
    report = build_gis_quality_certification(
        cfg.project_root,
        profile=args.profile,
        fixture_path=args.fixture,
        command=command,
    )
    emit_payload(report, args.format)
    return 0 if report["status"] == GIS_QUALITY_OK else 2


def run_certify_answer_trace_quality(args: argparse.Namespace, cfg: Settings) -> int:
    command = ["mucaro", "certify", "answer-trace-quality"]
    if args.profile != ANSWER_TRACE_QUALITY_PROFILE:
        command.extend(["--profile", args.profile])
    if args.fixture != DEFAULT_ANSWER_TRACE_FIXTURE:
        command.extend(["--fixture", str(args.fixture)])
    if args.min_case_pass_rate != 1.0:
        command.extend(["--min-case-pass-rate", str(args.min_case_pass_rate)])
    if args.allow_no_negative_cases:
        command.append("--allow-no-negative-cases")
    report = build_answer_trace_quality_certification(
        cfg.project_root,
        profile=args.profile,
        fixture_path=args.fixture,
        min_case_pass_rate=args.min_case_pass_rate,
        require_negative_cases=not args.allow_no_negative_cases,
        command=command,
    )
    emit_payload(report, args.format)
    return 0 if report["status"] == ANSWER_TRACE_QUALITY_OK else 2


def run_certify_operator_workflow(args: argparse.Namespace, cfg: Settings) -> int:
    command = ["mucaro", "certify", "operator-workflow"]
    if args.profile != OPERATOR_WORKFLOW_PROFILE:
        command.extend(["--profile", args.profile])
    report = build_operator_workflow_certification(
        cfg.project_root,
        profile=args.profile,
        command=command,
    )
    emit_payload(report, args.format)
    return 0 if report["status"] == OPERATOR_WORKFLOW_OK else 2


def run_contracts_list(args: argparse.Namespace, cfg: Settings) -> int:
    payload = list_contracts(cfg.project_root if (cfg.project_root / "schemas").is_dir() else None)
    if args.format == "text":
        print(payload["status"])
        for family in payload["families"]:
            kinds = ",".join(row["kind"] for row in family["record_kinds"])
            print(f"{family['family']} {kinds}")
        return 0
    emit_payload(payload, args.format)
    return 0


def run_contracts_validate(args: argparse.Namespace, cfg: Settings) -> int:
    try:
        record = json.loads(Path(args.path).read_text(encoding="utf-8"))
        errors = contract_errors(args.kind, record)
    except KeyError as exc:
        raise MucaroCLIError("ERROR_CONTRACT_KIND_UNKNOWN", args.kind) from exc
    except json.JSONDecodeError as exc:
        raise MucaroCLIError("ERROR_CONTRACT_JSON_INVALID", str(exc)) from exc
    payload = {"status": "CONTRACT_VALID" if not errors else "ERROR_CONTRACT_VIOLATION", "kind": args.kind, "errors": errors}
    emit_payload(payload, args.format)
    return 0 if not errors else 1


def run_capability_contracts(args: argparse.Namespace, cfg: Settings) -> int:
    del cfg
    report = build_capability_contract_report()
    emit_payload(report, args.format)
    return 0 if report.get("status") == "ADVANCED_CAPABILITY_CONTRACTS_READY" else 2


def run_capability_validate_gis_report(args: argparse.Namespace, cfg: Settings) -> int:
    path = args.report_path
    if not path.is_absolute():
        path = cfg.project_root / path
    report = validate_gis_report_file(path)
    emit_payload(report, args.format)
    return 0 if report.get("status") == "CAPABILITY_OUTPUT_CONTRACT_OK" else 2


def run_capability_validate_ocr_report(args: argparse.Namespace, cfg: Settings) -> int:
    path = args.report_path
    if not path.is_absolute():
        path = cfg.project_root / path
    report = validate_ocr_report_file(path)
    emit_payload(report, args.format)
    return 0 if report.get("status") == "CAPABILITY_OUTPUT_CONTRACT_OK" else 2


def run_capability_validate_execution_report(args: argparse.Namespace, cfg: Settings) -> int:
    path = args.report_path
    if not path.is_absolute():
        path = cfg.project_root / path
    report = validate_execution_lineage_file(path)
    emit_payload(report, args.format)
    return 0 if report.get("status") == "CAPABILITY_OUTPUT_CONTRACT_OK" else 2


def run_capability_validate_retrieval_output(args: argparse.Namespace, cfg: Settings) -> int:
    path = args.report_path
    if not path.is_absolute():
        path = cfg.project_root / path
    report = validate_retrieval_output_file(path)
    emit_payload(report, args.format)
    return 0 if report.get("status") == "CAPABILITY_OUTPUT_CONTRACT_OK" else 2


def run_capability_validate_web_snapshot(args: argparse.Namespace, cfg: Settings) -> int:
    path = args.snapshot_path
    if not path.is_absolute():
        path = cfg.project_root / path
    report = validate_web_snapshot_file(path)
    emit_payload(report, args.format)
    return 0 if report.get("status") == "CAPABILITY_OUTPUT_CONTRACT_OK" else 2


def run_capability_validate_coding_report(args: argparse.Namespace, cfg: Settings) -> int:
    path = args.report_path
    if not path.is_absolute():
        path = cfg.project_root / path
    report = validate_coding_output_file(path)
    emit_payload(report, args.format)
    return 0 if report.get("status") == "CAPABILITY_OUTPUT_CONTRACT_OK" else 2
