from __future__ import annotations

import argparse
import contextlib
import importlib.metadata
import json
import os
import signal
import subprocess
import sys
import time
import tomllib
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .answer_trace_eval import (
    ANSWER_TRACE_QUALITY_PROFILE,
    DEFAULT_ANSWER_TRACE_FIXTURE,
    format_answer_trace_eval_text,
    format_answer_trace_quality_certification_text,
)
from .config import Settings, settings
from .db import list_payloads
from .engine_cli import register_engine_commands, register_model_api_commands, register_pull_alias
from .execution_gate import analyze_task
from .gis_eval import (
    DEFAULT_GIS_EVAL_FIXTURE,
    GIS_QUALITY_PROFILE,
    format_gis_eval_text,
    format_gis_quality_certification_text,
)
from .ingestion import (
    IngestLimitError,
    get_index_status,
    get_sources,
    ingest_file,
    ingest_folder,
)
from .memory import (
    list_memory_items,
)
from .model_engine import EngineError
from .model_router import ModelProviderError, list_model_providers, model_provider_names, model_provider_status
from .model_scheduler import shutdown_all as shutdown_engines
from .model_store import ModelStoreError
from .offline import build_offline_manifest
from .operator_workflow_certification import (
    OPERATOR_WORKFLOW_PROFILE,
    format_operator_workflow_certification_text,
)
from .parser import ParseError
from .permission_engine import PermissionEngineError, PermissionRequest
from .permission_engine import require as require_permission
from .permission_leases import (
    PermissionLeaseError,
)
from .permissions import (
    DirectoryPermissionError,
    check_directory_permission,
    grant_directory,
    load_directory_grants,
)
from .portable_runtime_source import (
    DEFAULT_INSPECT_MAX_MEMBERS,
    DEFAULT_INSPECT_MAX_REGULAR_BYTES,
)
from .product_audit import build_product_audit
from .retrieval import MAX_TOP_K, MIN_TOP_K, RETRIEVAL_STRATEGIES
from .retrieval_eval import DEFAULT_FIXTURE, format_retrieval_eval_text
from .retrieval_quality_certification import (
    RETRIEVAL_QUALITY_PROFILE,
    format_retrieval_quality_certification_text,
)
from .security import SecurityProfileError, build_security_report, enforce_startup_security
from .services import answer_question
from .terminal_projection import TERMINAL_VIEWS, TerminalProjectionError, build_terminal_snapshot
from .terminal_ui import TerminalUIError, render_terminal_snapshot, run_terminal_ui
from .tools import (
    list_tools,
)
from .validation import validate_project_json


class MucaroCLIError(RuntimeError):
    def __init__(self, status: str, detail: str, *, exit_code: int = 2) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.exit_code = exit_code


GOVERNANCE_REPORT_SCHEMA_VERSION = "mucaro_governance_report_v1"
GOVERNANCE_REPORT_DIR = Path("data") / "exports" / "governance_reports"
SUPPORT_BUNDLE_SCHEMA_VERSION = "mucaro_release_support_bundle_v1"
SUPPORT_BUNDLE_DIR = Path("data") / "exports" / "support_bundles"
NEXT_ACTIONS_SCHEMA_VERSION = "mucaro_release_next_actions_v2"
NEXT_ACTIONS_DIR = Path("data") / "exports" / "release_next_actions"
HOSTED_INCIDENT_PACKET_SCHEMA_VERSION = "mucaro_hosted_incident_packet_v1"
HOSTED_INCIDENT_PACKET_DIR = Path("data") / "exports" / "hosted_incident_packets"
RELEASE_REFRESH_LOG_SCHEMA_VERSION = "mucaro_release_refresh_log_v1"
RELEASE_REFRESH_LOG_DIR = Path("data") / "exports" / "release_refresh_logs"
RELEASE_HANDOFF_REFRESH_STEPS = ("local_release", "python_dist", "source_artifact", "fresh_clone")


def parse_port(value: str) -> int:
    try:
        port = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("PORT_MUST_BE_INTEGER") from exc
    if port < 1 or port > 65535:
        raise argparse.ArgumentTypeError("PORT_RANGE:1-65535")
    return port


def package_version() -> str:
    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    if pyproject.exists():
        try:
            return str(tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["version"])
        except (KeyError, tomllib.TOMLDecodeError):
            pass
    try:
        return importlib.metadata.version("mucaro-ai")
    except importlib.metadata.PackageNotFoundError:
        return "0.1.23-dev"


def parse_json_object(value: str) -> dict[str, Any]:
    try:
        payload = json.loads(value)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError("JSON_OBJECT_INVALID") from exc
    if not isinstance(payload, dict):
        raise argparse.ArgumentTypeError("JSON_OBJECT_REQUIRED")
    return payload


def parse_top_k(value: str) -> int:
    try:
        top_k = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("TOP_K_MUST_BE_INTEGER") from exc
    if top_k < MIN_TOP_K or top_k > MAX_TOP_K:
        raise argparse.ArgumentTypeError(f"TOP_K_RANGE:{MIN_TOP_K}-{MAX_TOP_K}")
    return top_k


def parse_non_negative_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("NON_NEGATIVE_INTEGER_REQUIRED") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError("NON_NEGATIVE_INTEGER_REQUIRED")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mucaro",
        description="Command line interface for the local-first Mucaro AI.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {package_version()}")
    subcommands = parser.add_subparsers(dest="command", required=True)

    ask = subcommands.add_parser("ask", help="Ask a cited retrieval question.")
    ask.add_argument("query", nargs="+", help="Question to answer from ingested local sources.")
    ask.add_argument("--top-k", type=parse_top_k, default=5, help=f"Maximum retrieved chunks to use ({MIN_TOP_K}-{MAX_TOP_K}).")
    ask.add_argument("--strategy", choices=sorted(RETRIEVAL_STRATEGIES), default="hybrid", help="Retrieval strategy to use.")
    ask.add_argument("--provider", choices=model_provider_names(), help="Model provider override.")
    ask.add_argument("--model", help="Model name override.")
    ask.add_argument("--allow-mock-fallback", action="store_true", help="Permit explicit offline mock fallback when the selected route is unavailable.")
    ask.add_argument("--allow-live", action="store_true", help="Explicitly allow a live model provider route.")
    ask.add_argument("--require-offline", action="store_true", help="Require an offline model route.")
    ask.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    ask.add_argument("--no-persist", action="store_true", help="Do not write the run to SQLite.")
    ask.set_defaults(handler=run_ask)

    ingest = subcommands.add_parser("ingest", help="Ingest a supported file or folder.")
    ingest.add_argument("path", nargs="?", default="data/input", help="File or folder to ingest.")
    ingest.add_argument(
        "--grant-directory-access",
        action="store_true",
        help="Prompt to grant access when PATH is outside the project directory.",
    )
    ingest.add_argument("--format", choices=["json", "text"], default="text", help="Output format.")
    ingest.set_defaults(handler=run_ingest)

    doctor = subcommands.add_parser("doctor", help="Check local assistant readiness.")
    doctor.add_argument("--format", choices=["json", "text"], default="text", help="Output format.")
    doctor.add_argument("--strict", action="store_true", help="Exit nonzero when warnings or failures are present.")
    doctor.set_defaults(handler=run_doctor)

    for command_name, command_help in (
        ("tui", "Open the persistent full-screen terminal workspace."),
        ("agent", "Alias for the persistent terminal agent workspace."),
    ):
        tui = subcommands.add_parser(command_name, help=command_help)
        tui.add_argument("--conversation", help="Open an existing conversation id; defaults to the most recently updated session.")
        tui.add_argument("--view", choices=TERMINAL_VIEWS, default="current", help="Initial terminal workspace view.")
        tui.add_argument(
            "--mode",
            choices=["plan", "interactive", "auto", "autopilot"],
            default="interactive",
            help="Initial execution mode. Autopilot requires an existing checkpoint and explicit authorization.",
        )
        tui.add_argument(
            "--snapshot",
            action="store_true",
            help="Render one headless terminal frame and exit without requiring a TTY.",
        )
        tui.add_argument("--width", type=int, default=120, help="Snapshot width; minimum 72.")
        tui.add_argument("--height", type=int, default=40, help="Snapshot height; minimum 20.")
        tui.set_defaults(handler=run_tui)

    models = subcommands.add_parser("models", help="Inspect model provider readiness.")
    models_subcommands = models.add_subparsers(dest="models_command", required=True)

    models_list = models_subcommands.add_parser("list", help="List configured model providers.")
    models_list.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    models_list.set_defaults(handler=run_models_list)

    models_status = models_subcommands.add_parser("status", help="Show readiness for one model provider.")
    models_status.add_argument("provider", nargs="?", default=None, help="Provider name; defaults to the configured provider.")
    models_status.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    models_status.set_defaults(handler=run_models_status)

    register_engine_commands(subcommands)
    register_pull_alias(subcommands)
    register_model_api_commands(subcommands)

    audit = subcommands.add_parser("audit", help="Audit product completion against the target objective.")
    audit_subcommands = audit.add_subparsers(dest="audit_command", required=True)

    audit_product = audit_subcommands.add_parser("product", help="Audit ChatGPT/Claude-like product gaps.")
    audit_product.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    audit_product.add_argument("--strict", action="store_true", help="Exit nonzero while product gaps remain open.")
    audit_product.set_defaults(handler=run_audit_product)

    audit_roadmap = audit_subcommands.add_parser("roadmap", help="Group product audit gaps into development stages.")
    audit_roadmap.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    audit_roadmap.add_argument("--strict", action="store_true", help="Exit nonzero while roadmap stages remain open.")
    audit_roadmap.set_defaults(handler=run_audit_roadmap)

    audit_completion = audit_subcommands.add_parser(
        "completion",
        help="Audit release-grade completion against the active Mucaro AI goal.",
    )
    audit_completion.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    audit_completion.add_argument("--strict", action="store_true", help="Exit nonzero until every completion requirement passes.")
    audit_completion.add_argument(
        "--include-github",
        action="store_true",
        help="Include live GitHub governance evidence in the completion audit.",
    )
    audit_completion.add_argument(
        "--github-workflow",
        default="CI",
        help="Primary GitHub Actions workflow name to inspect with --include-github.",
    )
    audit_completion.add_argument(
        "--probe-workflow",
        default="CI Startup Probe",
        help="Manual-only startup probe workflow name to inspect with --include-github.",
    )
    audit_completion.set_defaults(handler=run_audit_completion)

    eval_cmd = subcommands.add_parser("eval", help="Run measurable local quality evaluations.")
    eval_subcommands = eval_cmd.add_subparsers(dest="eval_command", required=True)

    eval_retrieval = eval_subcommands.add_parser("retrieval", help="Evaluate local retrieval strategies against a fixture.")
    eval_retrieval.add_argument("--fixture", type=Path, default=DEFAULT_FIXTURE, help="Retrieval evaluation fixture path.")
    eval_retrieval.add_argument("--top-k", type=parse_top_k, default=5, help=f"Maximum retrieved chunks to score ({MIN_TOP_K}-{MAX_TOP_K}).")
    eval_retrieval.add_argument("--min-hybrid-recall", type=float, default=0.80, help="Minimum recall@k required for hybrid retrieval.")
    eval_retrieval.add_argument("--min-no-context-accuracy", type=float, default=1.00, help="Minimum no-context accuracy required for every retrieval strategy.")
    eval_retrieval.add_argument("--min-semantic-recall", type=float, default=0.80, help="Minimum recall@k required for semantic retrieval.")
    eval_retrieval.add_argument("--min-semantic-no-context", type=float, default=1.00, help="Minimum no-context accuracy required for semantic retrieval.")
    eval_retrieval.add_argument("--min-hybrid-precision", type=float, default=0.20, help="Minimum context precision@k required for hybrid retrieval.")
    eval_retrieval.add_argument("--min-semantic-precision", type=float, default=0.20, help="Minimum context precision@k required for semantic retrieval.")
    eval_retrieval.add_argument("--min-expected-binding-recall", type=float, default=0.95, help="Minimum expected binding recall@k required for every retrieval strategy.")
    eval_retrieval.add_argument("--min-multi-binding-full-hit", type=float, default=0.60, help="Minimum multi-binding full-hit rate required for every retrieval strategy.")
    eval_retrieval.add_argument("--min-distractor-free-rate", type=float, default=1.00, help="Minimum distractor-free query rate required for every retrieval strategy.")
    eval_retrieval.add_argument("--min-category-recall", type=float, default=0.0, help="Optional minimum recall@k required for every positive-query category.")
    eval_retrieval.add_argument("--min-source-formats", type=parse_non_negative_int, default=0, help="Optional minimum distinct source_format values required by the fixture.")
    eval_retrieval.add_argument(
        "--min-category-binding-recall",
        type=float,
        default=0.0,
        help="Optional minimum expected-binding recall@k required for every positive-query category.",
    )
    eval_retrieval.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    eval_retrieval.set_defaults(handler=run_eval_retrieval)

    eval_answer_trace = eval_subcommands.add_parser(
        "answer-trace",
        help="Evaluate cited-answer traceability against a fixture.",
    )
    eval_answer_trace.add_argument(
        "--fixture",
        type=Path,
        default=DEFAULT_ANSWER_TRACE_FIXTURE,
        help="Answer-trace evaluation fixture path.",
    )
    eval_answer_trace.add_argument("--min-case-pass-rate", type=float, default=1.0, help="Minimum fixture case pass rate.")
    eval_answer_trace.add_argument(
        "--allow-no-negative-cases",
        action="store_true",
        help="Do not require at least one negative citation case in the fixture.",
    )
    eval_answer_trace.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    eval_answer_trace.set_defaults(handler=run_eval_answer_trace)

    eval_gis = eval_subcommands.add_parser(
        "gis",
        help="Evaluate local GIS receipts against a fixture manifest.",
    )
    eval_gis.add_argument("--fixture", type=Path, default=DEFAULT_GIS_EVAL_FIXTURE, help="GIS evaluation fixture path.")
    eval_gis.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    eval_gis.set_defaults(handler=run_eval_gis)

    certify = subcommands.add_parser("certify", help="Inspect release certification readiness.")
    certify_subcommands = certify.add_subparsers(dest="certify_command", required=True)

    certify_status = certify_subcommands.add_parser(
        "status",
        help="Show local release readiness before running full certification gates.",
    )
    certify_status.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    certify_status.add_argument("--strict", action="store_true", help="Exit nonzero when warnings or failures are present.")
    certify_status.add_argument(
        "--include-github",
        action="store_true",
        help="Include read-only GitHub branch, CI, and remote tag governance checks when gh is available.",
    )
    certify_status.add_argument(
        "--github-workflow",
        default="CI",
        help="GitHub Actions workflow name to use for hosted CI evidence with --include-github.",
    )
    certify_status.set_defaults(handler=run_certify_status)

    certify_github = certify_subcommands.add_parser(
        "github-actions",
        help="Diagnose read-only GitHub Actions governance and hosted runner startup.",
    )
    certify_github.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    certify_github.add_argument("--strict", action="store_true", help="Exit nonzero when warnings or failures are present.")
    certify_github.add_argument("--workflow", default="CI", help="Primary GitHub Actions workflow name to inspect.")
    certify_github.add_argument(
        "--probe-workflow",
        default="CI Startup Probe",
        help="Manual-only startup probe workflow name to inspect.",
    )
    certify_github.set_defaults(handler=run_certify_github_actions)

    certify_retrieval = certify_subcommands.add_parser(
        "retrieval-quality",
        help="Certify release retrieval quality against the calibrated fixture profile.",
    )
    certify_retrieval.add_argument(
        "--profile",
        default=RETRIEVAL_QUALITY_PROFILE,
        help="Named retrieval-quality profile to record in the release receipt.",
    )
    certify_retrieval.add_argument(
        "--top-k",
        type=parse_top_k,
        default=5,
        help=f"Maximum retrieved chunks to score ({MIN_TOP_K}-{MAX_TOP_K}).",
    )
    certify_retrieval.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    certify_retrieval.set_defaults(handler=run_certify_retrieval_quality)

    certify_answer_trace = certify_subcommands.add_parser(
        "answer-trace-quality",
        help="Certify cited-answer traceability against the release fixture profile.",
    )
    certify_answer_trace.add_argument(
        "--profile",
        default=ANSWER_TRACE_QUALITY_PROFILE,
        help="Named answer-trace profile to record in the release receipt.",
    )
    certify_answer_trace.add_argument(
        "--fixture",
        type=Path,
        default=DEFAULT_ANSWER_TRACE_FIXTURE,
        help="Answer-trace evaluation fixture path.",
    )
    certify_answer_trace.add_argument("--min-case-pass-rate", type=float, default=1.0, help="Minimum fixture case pass rate.")
    certify_answer_trace.add_argument(
        "--allow-no-negative-cases",
        action="store_true",
        help="Do not require at least one negative citation case in the fixture.",
    )
    certify_answer_trace.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    certify_answer_trace.set_defaults(handler=run_certify_answer_trace_quality)

    certify_gis = certify_subcommands.add_parser(
        "gis-quality",
        help="Certify GIS fixture quality against the release fixture manifest.",
    )
    certify_gis.add_argument(
        "--profile",
        default=GIS_QUALITY_PROFILE,
        help="Named GIS-quality profile to record in the release receipt.",
    )
    certify_gis.add_argument("--fixture", type=Path, default=DEFAULT_GIS_EVAL_FIXTURE, help="GIS evaluation fixture path.")
    certify_gis.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    certify_gis.set_defaults(handler=run_certify_gis_quality)

    certify_operator_workflow = certify_subcommands.add_parser(
        "operator-workflow",
        help="Certify the local CLI operator workflow boundary.",
    )
    certify_operator_workflow.add_argument(
        "--profile",
        default=OPERATOR_WORKFLOW_PROFILE,
        help="Named operator-workflow profile to record in the release receipt.",
    )
    certify_operator_workflow.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    certify_operator_workflow.set_defaults(handler=run_certify_operator_workflow)

    sources = subcommands.add_parser("sources", help="Inspect and manage ingested sources.")
    sources_subcommands = sources.add_subparsers(dest="sources_command", required=True)

    sources_list = sources_subcommands.add_parser("list", help="List ingested sources and index status.")
    sources_list.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    sources_list.set_defaults(handler=run_sources_list)

    sources_reindex = sources_subcommands.add_parser("reindex", help="Rebuild the local persistent retrieval index.")
    sources_reindex.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    sources_reindex.set_defaults(handler=run_sources_reindex)

    sources_delete = sources_subcommands.add_parser("delete", help="Delete one ingested source by source_id.")
    sources_delete.add_argument("source_id", help="Source identifier to remove from the local source library.")
    sources_delete.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    sources_delete.set_defaults(handler=run_sources_delete)

    sources_ingest_web_snapshot = sources_subcommands.add_parser(
        "ingest-web-snapshot",
        help="Ingest one governed web snapshot as a citeable local source.",
    )
    sources_ingest_web_snapshot.add_argument("snapshot_path", help="Path to a mucaro web snapshot JSON file.")
    sources_ingest_web_snapshot.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    sources_ingest_web_snapshot.set_defaults(handler=run_sources_ingest_web_snapshot)

    gis = subcommands.add_parser("gis", help="Run local GIS inspections and spatial joins with receipts.")
    gis_subcommands = gis.add_subparsers(dest="gis_command", required=True)

    gis_inspect = gis_subcommands.add_parser("inspect", help="Inspect a GeoJSON FeatureCollection and write a GIS receipt.")
    gis_inspect.add_argument("geojson_path", help="Path to a GeoJSON FeatureCollection.")
    gis_inspect.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    gis_inspect.set_defaults(handler=run_gis_inspect)

    gis_point_in_polygon = gis_subcommands.add_parser(
        "point-in-polygon",
        help="Join point GeoJSON features to polygon GeoJSON features and write a GIS receipt.",
    )
    gis_point_in_polygon.add_argument("points_path", help="Path to point GeoJSON FeatureCollection.")
    gis_point_in_polygon.add_argument("polygons_path", help="Path to polygon GeoJSON FeatureCollection.")
    gis_point_in_polygon.add_argument(
        "--allow-crs-mismatch",
        action="store_true",
        help="Permit point/polygon CRS mismatch while preserving the mismatch in the receipt.",
    )
    gis_point_in_polygon.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    gis_point_in_polygon.set_defaults(handler=run_gis_point_in_polygon)

    gis_compare = gis_subcommands.add_parser(
        "compare",
        help="Compare GeoJSON geometries and write an equality/topology receipt.",
    )
    gis_compare.add_argument("left_path", help="Path to the left GeoJSON FeatureCollection.")
    gis_compare.add_argument("right_path", help="Path to the right GeoJSON FeatureCollection.")
    gis_compare.add_argument(
        "--match-on",
        choices=["id", "index"],
        default="id",
        help="Feature matching key.",
    )
    gis_compare.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    gis_compare.set_defaults(handler=run_gis_compare)

    gis_overlay = gis_subcommands.add_parser(
        "overlay",
        help="Overlay matched polygon GeoJSON features and write a derived-output receipt.",
    )
    gis_overlay.add_argument("left_path", help="Path to the left GeoJSON FeatureCollection.")
    gis_overlay.add_argument("right_path", help="Path to the right GeoJSON FeatureCollection.")
    gis_overlay.add_argument(
        "--operation",
        dest="overlay_operation",
        choices=["difference", "intersection", "symmetric_difference", "union"],
        default="intersection",
        help="Planar overlay operation to apply to matched polygon pairs.",
    )
    gis_overlay.add_argument(
        "--match-on",
        choices=["id", "index"],
        default="id",
        help="Feature matching key.",
    )
    gis_overlay.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    gis_overlay.set_defaults(handler=run_gis_overlay)

    gis_reproject = gis_subcommands.add_parser(
        "reproject",
        help="Reproject a GeoJSON FeatureCollection and write a CRS transformation receipt.",
    )
    gis_reproject.add_argument("geojson_path", help="Path to a GeoJSON FeatureCollection.")
    gis_reproject.add_argument("--target-crs", required=True, help="Target CRS identifier, currently EPSG:4326 or EPSG:3857.")
    gis_reproject.add_argument("--source-crs", help="Optional operator override for the source CRS.")
    gis_reproject.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    gis_reproject.set_defaults(handler=run_gis_reproject)

    gis_reproject_crs = gis_subcommands.add_parser(
        "reproject-crs",
        help="Reproject GeoJSON with pyproj/PROJ and freeze the selected transformation pipeline.",
    )
    gis_reproject_crs.add_argument("geojson_path", help="Path to a GeoJSON FeatureCollection.")
    gis_reproject_crs.add_argument("--target-crs", required=True, help="Any CRS identifier parseable by pyproj/PROJ.")
    gis_reproject_crs.add_argument("--source-crs", help="Optional operator override for the source CRS.")
    gis_reproject_crs.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    gis_reproject_crs.set_defaults(handler=run_gis_reproject_crs)

    gis_csv_points = gis_subcommands.add_parser(
        "csv-points",
        help="Convert CSV longitude/latitude rows into GeoJSON point features and write a GIS receipt.",
    )
    gis_csv_points.add_argument("csv_path", help="Path to a CSV file with point coordinates.")
    gis_csv_points.add_argument("--lat-column", required=True, help="Latitude column name.")
    gis_csv_points.add_argument("--lon-column", required=True, help="Longitude column name.")
    gis_csv_points.add_argument("--id-column", help="Optional feature ID column name.")
    gis_csv_points.add_argument("--crs", default="EPSG:4326", help="CRS identifier to record on the GeoJSON output.")
    gis_csv_points.add_argument("--delimiter", default=",", help="Single-character CSV delimiter.")
    gis_csv_points.add_argument(
        "--skip-invalid-rows",
        action="store_true",
        help="Skip invalid coordinate rows and record them in the receipt.",
    )
    gis_csv_points.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    gis_csv_points.set_defaults(handler=run_gis_csv_points)

    gis_filter_bbox = gis_subcommands.add_parser(
        "filter-bbox",
        help="Filter whole GeoJSON features by bounding-box extent and write a GIS receipt.",
    )
    gis_filter_bbox.add_argument("geojson_path", help="Path to a GeoJSON FeatureCollection.")
    gis_filter_bbox.add_argument("--min-x", type=float, required=True, help="Minimum X/longitude of the query bounding box.")
    gis_filter_bbox.add_argument("--min-y", type=float, required=True, help="Minimum Y/latitude of the query bounding box.")
    gis_filter_bbox.add_argument("--max-x", type=float, required=True, help="Maximum X/longitude of the query bounding box.")
    gis_filter_bbox.add_argument("--max-y", type=float, required=True, help="Maximum Y/latitude of the query bounding box.")
    gis_filter_bbox.add_argument(
        "--mode",
        choices=["intersects", "within"],
        default="intersects",
        help="Retain features whose bbox intersects the query bbox, or whose bbox is fully within it.",
    )
    gis_filter_bbox.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    gis_filter_bbox.set_defaults(handler=run_gis_filter_bbox)

    gis_clip_bbox = gis_subcommands.add_parser(
        "clip-bbox",
        help="Clip GeoJSON geometries to a bounding box and write retained/excluded accounting.",
    )
    gis_clip_bbox.add_argument("geojson_path", help="Path to a GeoJSON FeatureCollection.")
    gis_clip_bbox.add_argument("--min-x", type=float, required=True, help="Minimum X/longitude of the clipping bbox.")
    gis_clip_bbox.add_argument("--min-y", type=float, required=True, help="Minimum Y/latitude of the clipping bbox.")
    gis_clip_bbox.add_argument("--max-x", type=float, required=True, help="Maximum X/longitude of the clipping bbox.")
    gis_clip_bbox.add_argument("--max-y", type=float, required=True, help="Maximum Y/latitude of the clipping bbox.")
    gis_clip_bbox.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    gis_clip_bbox.set_defaults(handler=run_gis_clip_bbox)

    gis_measure = gis_subcommands.add_parser(
        "measure",
        help="Measure GeoJSON feature area/length with planar or geodesic receipts.",
    )
    gis_measure.add_argument("geojson_path", help="Path to a GeoJSON FeatureCollection.")
    gis_measure.add_argument(
        "--measurement-mode",
        choices=["planar", "geodesic"],
        default="planar",
        help="Measurement adapter. Geodesic mode requires EPSG:4326 and reports meters.",
    )
    gis_measure.add_argument(
        "--coordinate-units",
        default="source_crs_units",
        help="Label for source coordinate units; geodesic mode records this as input units and reports meter outputs.",
    )
    gis_measure.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    gis_measure.set_defaults(handler=run_gis_measure)

    gis_repair_topology = gis_subcommands.add_parser(
        "repair-topology",
        help="Explicitly repair invalid planar XY GeoJSON topology with before/after geometry hashes.",
    )
    gis_repair_topology.add_argument("geojson_path", help="Path to a GeoJSON FeatureCollection.")
    gis_repair_topology.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    gis_repair_topology.set_defaults(handler=run_gis_repair_topology)

    gis_measure_ellipsoidal = gis_subcommands.add_parser(
        "measure-ellipsoidal",
        help="Measure EPSG:4326 GeoJSON on the WGS84 ellipsoid with pyproj Geod.",
    )
    gis_measure_ellipsoidal.add_argument("geojson_path", help="Path to an EPSG:4326 GeoJSON FeatureCollection.")
    gis_measure_ellipsoidal.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    gis_measure_ellipsoidal.set_defaults(handler=run_gis_measure_ellipsoidal)

    gis_inspect_vector = gis_subcommands.add_parser(
        "inspect-vector",
        help="Inspect a GeoJSON, GeoPackage, or Shapefile source manifestation without inferring cross-format identity.",
    )
    gis_inspect_vector.add_argument("vector_path", help="Path to a supported vector source.")
    gis_inspect_vector.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    gis_inspect_vector.set_defaults(handler=run_gis_inspect_vector)

    gis_inspect_raster = gis_subcommands.add_parser(
        "inspect-raster",
        help="Inspect a rasterio-readable local raster with band and NODATA accounting.",
    )
    gis_inspect_raster.add_argument("raster_path", help="Path to a local raster source.")
    gis_inspect_raster.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    gis_inspect_raster.set_defaults(handler=run_gis_inspect_raster)

    gis_sample_raster = gis_subcommands.add_parser(
        "sample-raster",
        help="Sample raster values at explicit coordinates already expressed in the raster CRS.",
    )
    gis_sample_raster.add_argument("raster_path", help="Path to a local raster source.")
    gis_sample_raster.add_argument(
        "--point",
        action="append",
        nargs=2,
        type=float,
        metavar=("X", "Y"),
        required=True,
        help="Coordinate pair in the raster CRS; repeat for multiple points.",
    )
    gis_sample_raster.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    gis_sample_raster.set_defaults(handler=run_gis_sample_raster)

    gis_clip_raster = gis_subcommands.add_parser(
        "clip-raster-bbox",
        help="Clip a raster to an axis-aligned bounding box in the raster CRS.",
    )
    gis_clip_raster.add_argument("raster_path", help="Path to a local raster source.")
    gis_clip_raster.add_argument("--min-x", type=float, required=True, help="Minimum X coordinate.")
    gis_clip_raster.add_argument("--min-y", type=float, required=True, help="Minimum Y coordinate.")
    gis_clip_raster.add_argument("--max-x", type=float, required=True, help="Maximum X coordinate.")
    gis_clip_raster.add_argument("--max-y", type=float, required=True, help="Maximum Y coordinate.")
    gis_clip_raster.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    gis_clip_raster.set_defaults(handler=run_gis_clip_raster)

    gis_vector_raster = gis_subcommands.add_parser(
        "vector-raster",
        help="Summarize raster cells covered by GeoJSON features using explicit cell-center inclusion.",
    )
    gis_vector_raster.add_argument("vector_path", help="Path to a GeoJSON FeatureCollection.")
    gis_vector_raster.add_argument("raster_path", help="Path to a local raster source.")
    gis_vector_raster.add_argument("--band", type=int, default=1, help="One-based raster band index.")
    gis_vector_raster.add_argument("--inclusion-rule", choices=["cell_center", "fractional_coverage"], default="cell_center", help="Cell-center or projected planar fractional coverage inclusion.")
    gis_vector_raster.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    gis_vector_raster.set_defaults(handler=run_gis_vector_raster)

    gis_zonal_stats = gis_subcommands.add_parser(
        "zonal-stats",
        help="Compute bounded per-feature raster statistics using explicit cell-center inclusion.",
    )
    gis_zonal_stats.add_argument("vector_path", help="Path to a GeoJSON FeatureCollection.")
    gis_zonal_stats.add_argument("raster_path", help="Path to a local raster source.")
    gis_zonal_stats.add_argument("--band", type=int, default=1, help="One-based raster band index.")
    gis_zonal_stats.add_argument("--inclusion-rule", choices=["cell_center", "fractional_coverage"], default="cell_center", help="Cell-center or projected planar fractional coverage inclusion.")
    gis_zonal_stats.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    gis_zonal_stats.set_defaults(handler=run_gis_zonal_stats)

    gis_resample_raster = gis_subcommands.add_parser(
        "resample-raster",
        help="Transactionally resample a raster to explicit dimensions while preserving extent, CRS, and NODATA metadata.",
    )
    gis_resample_raster.add_argument("raster_path", help="Path to a local raster source.")
    gis_resample_raster.add_argument("--width", type=int, required=True, help="Positive output pixel width.")
    gis_resample_raster.add_argument("--height", type=int, required=True, help="Positive output pixel height.")
    gis_resample_raster.add_argument("--method", choices=["nearest", "bilinear"], default="nearest", help="Bounded resampling method.")
    gis_resample_raster.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    gis_resample_raster.set_defaults(handler=run_gis_resample_raster)

    gis_derive_terrain = gis_subcommands.add_parser(
        "derive-terrain",
        help="Derive slope and aspect from a projected metre elevation raster using complete 3x3 neighborhoods.",
    )
    gis_derive_terrain.add_argument("raster_path", help="Path to a local projected elevation raster.")
    gis_derive_terrain.add_argument("--band", type=int, default=1, help="One-based elevation band index.")
    gis_derive_terrain.add_argument(
        "--elevation-units",
        choices=["meters"],
        required=True,
        help="Explicit vertical units for the selected elevation band.",
    )
    gis_derive_terrain.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    gis_derive_terrain.set_defaults(handler=run_gis_derive_terrain)

    gis_derive_hillshade = gis_subcommands.add_parser(
        "derive-hillshade",
        help="Derive bounded 0..255 hillshade from certified slope/aspect terrain lineage.",
    )
    gis_derive_hillshade.add_argument("raster_path", help="Path to a local projected elevation raster.")
    gis_derive_hillshade.add_argument("--band", type=int, default=1, help="One-based elevation band index.")
    gis_derive_hillshade.add_argument(
        "--elevation-units",
        choices=["meters"],
        required=True,
        help="Explicit vertical units for the selected elevation band.",
    )
    gis_derive_hillshade.add_argument(
        "--azimuth",
        type=float,
        default=315.0,
        help="Light-source azimuth in degrees clockwise from north, in [0,360).",
    )
    gis_derive_hillshade.add_argument(
        "--altitude",
        type=float,
        default=45.0,
        help="Light-source altitude in degrees above the horizon, in (0,90].",
    )
    gis_derive_hillshade.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    gis_derive_hillshade.set_defaults(handler=run_gis_derive_hillshade)

    gis_condition_depressions = gis_subcommands.add_parser(
        "condition-depressions",
        help="Fill bounded enclosed raster depressions to their lowest reachable spill elevation.",
    )
    gis_condition_depressions.add_argument("raster_path", help="Path to a local projected elevation raster.")
    gis_condition_depressions.add_argument("--band", type=int, default=1, help="One-based elevation band index.")
    gis_condition_depressions.add_argument(
        "--elevation-units",
        choices=["meters"],
        required=True,
        help="Explicit vertical units for the selected elevation band.",
    )
    gis_condition_depressions.add_argument(
        "--maximum-fill-depth-m",
        type=float,
        required=True,
        help="Fail closed when any cell would need a larger fill depth in metres.",
    )
    gis_condition_depressions.add_argument(
        "--format",
        choices=["json", "text"],
        default="json",
        help="Output format.",
    )
    gis_condition_depressions.set_defaults(handler=run_gis_condition_depressions)

    gis_derive_d8_flow = gis_subcommands.add_parser(
        "derive-d8-flow",
        help="Derive bounded D8 direction, accumulation, contributing area, and explicit terminal states.",
    )
    gis_derive_d8_flow.add_argument("raster_path", help="Path to a local projected elevation raster.")
    gis_derive_d8_flow.add_argument("--band", type=int, default=1, help="One-based elevation band index.")
    gis_derive_d8_flow.add_argument(
        "--elevation-units",
        choices=["meters"],
        required=True,
        help="Explicit vertical units for the selected elevation band.",
    )
    gis_derive_d8_flow.add_argument(
        "--elevation-tolerance-m",
        type=float,
        default=0.0,
        help="Non-negative elevation difference treated as level, in metres.",
    )
    gis_derive_d8_flow.add_argument(
        "--gradient-tie-tolerance",
        type=float,
        default=1e-12,
        help="Non-negative absolute tolerance for tied top descent gradients.",
    )
    gis_derive_d8_flow.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    gis_derive_d8_flow.set_defaults(handler=run_gis_derive_d8_flow)

    gis_validate_corpus = gis_subcommands.add_parser(
        "validate-corpus",
        help="Validate frozen authoritative GIS corpus bytes, provenance, schema, IDs, and geometries.",
    )
    gis_validate_corpus.add_argument("manifest_path", help="Path to a mucaro_gis_real_corpus_v1 manifest.")
    gis_validate_corpus.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    gis_validate_corpus.set_defaults(handler=run_gis_validate_corpus)

    gis_map_export = gis_subcommands.add_parser(
        "map-export-manifest",
        help="Bind an existing rendered map/export artifact to its renderer, extent, CRS, and source layers.",
    )
    gis_map_export.add_argument("output_path", help="Path to the existing rendered artifact.")
    gis_map_export.add_argument(
        "--layer",
        action="append",
        nargs=2,
        metavar=("PATH", "CRS"),
        required=True,
        help="Bound source layer path and declared CRS; repeat for multiple layers.",
    )
    gis_map_export.add_argument("--extent", nargs=4, type=float, metavar=("MIN_X", "MIN_Y", "MAX_X", "MAX_Y"), required=True)
    gis_map_export.add_argument("--output-crs", required=True, help="Declared CRS of the rendered output.")
    gis_map_export.add_argument("--renderer", required=True, help="Renderer name.")
    gis_map_export.add_argument("--renderer-version", required=True, help="Renderer version.")
    gis_map_export.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    gis_map_export.set_defaults(handler=run_gis_map_export_manifest)

    gis_map_render_validate = gis_subcommands.add_parser(
        "map-render-validate",
        help="Independently validate that a rendered map artifact decodes and contains bounded visible content.",
    )
    gis_map_render_validate.add_argument("output_path", help="Path to the rendered image artifact.")
    gis_map_render_validate.add_argument("--manifest", type=Path, help="Optional map export manifest to bind by output hash and path.")
    gis_map_render_validate.add_argument("--min-width", type=int, help="Required minimum image width in pixels.")
    gis_map_render_validate.add_argument("--min-height", type=int, help="Required minimum image height in pixels.")
    gis_map_render_validate.add_argument("--max-pixels", type=int, default=50_000_000, help="Maximum decoded pixel count.")
    gis_map_render_validate.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    gis_map_render_validate.set_defaults(handler=run_gis_map_render_validate)

    ocr = subcommands.add_parser("ocr", help="Run local OCR analysis with source-image receipts.")
    ocr_subcommands = ocr.add_subparsers(dest="ocr_command", required=True)

    ocr_analyze = ocr_subcommands.add_parser("analyze", help="Analyze a local image or PDF with local OCR engines.")
    ocr_analyze.add_argument("image_path", help="Path to a local image or PDF file.")
    ocr_analyze.add_argument("--language", default="eng", help="OCR language code passed to the local engine.")
    ocr_analyze.add_argument(
        "--layout",
        choices=["single_block", "auto"],
        default="single_block",
        help="OCR layout mode.",
    )
    ocr_analyze.add_argument("--tesseract-path", help="Explicit path to the local tesseract executable.")
    ocr_analyze.add_argument("--dpi", type=int, default=200, help="PDF render DPI; ignored for image inputs.")
    ocr_analyze.add_argument("--timeout-seconds", type=int, default=30, help="OCR engine timeout.")
    ocr_analyze.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    ocr_analyze.set_defaults(handler=run_ocr_analyze)

    ocr_structure = ocr_subcommands.add_parser(
        "structure",
        help="Derive a bounded multi-column, table, or form structure receipt from a saved image OCR receipt.",
    )
    ocr_structure.add_argument("report_path", help="Path to a saved mucaro_ocr_report_v1 JSON receipt.")
    ocr_structure.add_argument(
        "--kind",
        choices=["multi_column", "table", "form"],
        required=True,
        help="Bounded structure reconstruction mode.",
    )
    ocr_structure.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    ocr_structure.set_defaults(handler=run_ocr_structure)

    ocr_calibrate = ocr_subcommands.add_parser(
        "calibrate",
        help="Evaluate a saved image OCR receipt against independently authored span gold labels.",
    )
    ocr_calibrate.add_argument("report_path", help="Path to a saved mucaro_ocr_report_v1 JSON receipt.")
    ocr_calibrate.add_argument("gold_path", help="Path to MUCARO_OCR_CALIBRATION_GOLD/1.0 JSON labels.")
    ocr_calibrate.add_argument("--low-threshold", type=float, default=50.0, help="Confidence threshold below which a span is low-confidence.")
    ocr_calibrate.add_argument("--high-threshold", type=float, default=85.0, help="Confidence threshold at or above which a span is high-confidence.")
    ocr_calibrate.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    ocr_calibrate.set_defaults(handler=run_ocr_calibrate)

    flagpole = subcommands.add_parser("flagpole", help="Flagpole evidence tooling bound to exact Git SHAs.")
    flagpole_subcommands = flagpole.add_subparsers(dest="flagpole_command", required=True)
    flagpole_inventory = flagpole_subcommands.add_parser("inventory", help="Generate or verify the exact-tree inventory.")
    flagpole_inventory_subcommands = flagpole_inventory.add_subparsers(dest="flagpole_inventory_command", required=True)

    flagpole_inventory_generate = flagpole_inventory_subcommands.add_parser("generate", help="Write an inventory of the tracked tree at HEAD.")
    flagpole_inventory_generate.add_argument("--output", default="_architecture/mucaro_flagpole_tree_inventory_v1.json", help="Output path, relative to the project root.")
    flagpole_inventory_generate.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    flagpole_inventory_generate.set_defaults(handler=run_flagpole_inventory_generate)

    flagpole_inventory_verify = flagpole_inventory_subcommands.add_parser(
        "verify",
        help="Verify HEAD self-consistency, or a stored inventory against the exact commit it names.",
    )
    flagpole_inventory_verify.add_argument("--inventory", help="Stored inventory to verify as a receipt for its own source_sha.")
    flagpole_inventory_verify.add_argument("--require-clean", action="store_true", help="Fail when the worktree has modified or untracked files.")
    flagpole_inventory_verify.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    flagpole_inventory_verify.set_defaults(handler=run_flagpole_inventory_verify)

    conversations = subcommands.add_parser("conversations", help="Manage persistent local chat sessions.")
    conversations_subcommands = conversations.add_subparsers(dest="conversations_command", required=True)

    conversations_list = conversations_subcommands.add_parser("list", help="List saved conversations.")
    conversations_list.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    conversations_list.set_defaults(handler=run_conversations_list)

    conversations_create = conversations_subcommands.add_parser("create", help="Create a saved conversation.")
    conversations_create.add_argument("--title", default=None, help="Optional conversation title.")
    conversations_create.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    conversations_create.set_defaults(handler=run_conversations_create)

    conversations_show = conversations_subcommands.add_parser("show", help="Show one saved conversation.")
    conversations_show.add_argument("conversation_id", help="Conversation identifier.")
    conversations_show.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    conversations_show.set_defaults(handler=run_conversations_show)

    conversations_rename = conversations_subcommands.add_parser("rename", help="Rename one saved conversation.")
    conversations_rename.add_argument("conversation_id", help="Conversation identifier.")
    conversations_rename.add_argument("title", nargs="+", help="New conversation title.")
    conversations_rename.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    conversations_rename.set_defaults(handler=run_conversations_rename)

    conversations_delete = conversations_subcommands.add_parser("delete", help="Delete one saved conversation.")
    conversations_delete.add_argument("conversation_id", help="Conversation identifier.")
    conversations_delete.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    conversations_delete.set_defaults(handler=run_conversations_delete)

    conversations_ask = conversations_subcommands.add_parser("ask", help="Ask inside a saved conversation.")
    conversations_ask.add_argument("conversation_id", help="Conversation identifier.")
    conversations_ask.add_argument("query", nargs="+", help="Question to answer from ingested local sources.")
    conversations_ask.add_argument("--top-k", type=parse_top_k, default=5, help=f"Maximum retrieved chunks to use ({MIN_TOP_K}-{MAX_TOP_K}).")
    conversations_ask.add_argument("--strategy", choices=sorted(RETRIEVAL_STRATEGIES), default="hybrid", help="Retrieval strategy to use.")
    conversations_ask.add_argument("--provider", choices=model_provider_names(), help="Model provider override.")
    conversations_ask.add_argument("--model", help="Model name override.")
    conversations_ask.add_argument("--allow-mock-fallback", action="store_true", help="Permit explicit offline mock fallback when the selected route is unavailable.")
    conversations_ask.add_argument("--allow-live", action="store_true", help="Explicitly allow a live model provider route.")
    conversations_ask.add_argument("--require-offline", action="store_true", help="Require an offline model route.")
    conversations_ask.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    conversations_ask.set_defaults(handler=run_conversations_ask)

    runs = subcommands.add_parser("runs", help="Inspect persisted answer runs.")
    runs_subcommands = runs.add_subparsers(dest="runs_command", required=True)

    runs_list = runs_subcommands.add_parser("list", help="List persisted answer runs.")
    runs_list.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    runs_list.set_defaults(handler=run_runs_list)

    runs_summary = runs_subcommands.add_parser("summary", help="Summarize persisted answer runs.")
    runs_summary.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    runs_summary.set_defaults(handler=run_runs_summary)

    runs_show = runs_subcommands.add_parser("show", help="Show one persisted answer run.")
    runs_show.add_argument("run_id", help="Run identifier.")
    runs_show.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    runs_show.set_defaults(handler=run_runs_show)

    runs_context = runs_subcommands.add_parser(
        "context",
        help="Show canonical context/token usage for one persisted run.",
    )
    runs_context.add_argument("run_id", help="Run identifier.")
    runs_context.add_argument("--format", choices=["json", "text"], default="text", help="Output format.")
    runs_context.set_defaults(handler=run_runs_context)

    tools = subcommands.add_parser("tools", help="Request and audit approved local tool calls.")
    tools_subcommands = tools.add_subparsers(dest="tools_command", required=True)

    tools_list = tools_subcommands.add_parser("list", help="List locally allowed tools.")
    tools_list.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    tools_list.set_defaults(handler=run_tools_list)

    tools_requests = tools_subcommands.add_parser("requests", help="List tool-call requests.")
    tools_requests.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    tools_requests.set_defaults(handler=run_tools_requests)

    tools_request = tools_subcommands.add_parser("request", help="Create a pending tool-call request.")
    tools_request.add_argument("tool_name", help="Allowed tool name.")
    tools_request.add_argument("--arguments", type=parse_json_object, default={}, help="JSON object passed to the tool.")
    tools_request.add_argument("--reason", help="Optional reason recorded in the tool audit log.")
    tools_request.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    tools_request.set_defaults(handler=run_tools_request)

    tools_approve = tools_subcommands.add_parser("approve", help="Approve one pending tool-call request.")
    tools_approve.add_argument("tool_call_id", help="Tool call identifier.")
    tools_approve.add_argument("--reason", help="Optional approval reason.")
    tools_approve.add_argument("--arguments-sha256", help="Bind the approval to this argument digest (refuses stale views).")
    tools_approve.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    tools_approve.set_defaults(handler=run_tools_approve)

    tools_deny = tools_subcommands.add_parser("deny", help="Deny one pending tool-call request.")
    tools_deny.add_argument("tool_call_id", help="Tool call identifier.")
    tools_deny.add_argument("--reason", help="Optional denial reason.")
    tools_deny.add_argument("--arguments-sha256", help="Bind the denial to this argument digest (refuses stale views).")
    tools_deny.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    tools_deny.set_defaults(handler=run_tools_deny)

    tools_run = tools_subcommands.add_parser("run", help="Execute one approved tool-call request.")
    tools_run.add_argument("tool_call_id", help="Tool call identifier.")
    tools_run.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    tools_run.set_defaults(handler=run_tools_run)

    tools_cancel = tools_subcommands.add_parser("cancel", help="Cancel a pending or approved tool call that has not started.")
    tools_cancel.add_argument("tool_call_id", help="Tool call identifier.")
    tools_cancel.add_argument("--reason", help="Optional cancellation reason.")
    tools_cancel.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    tools_cancel.set_defaults(handler=run_tools_cancel)

    tools_verify = tools_subcommands.add_parser("verify-audit", help="Verify the tool audit hash chain.")
    tools_verify.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    tools_verify.set_defaults(handler=run_tools_verify_audit)

    offline = subcommands.add_parser("offline", help="Report which capabilities work without a network.")
    offline_subcommands = offline.add_subparsers(dest="offline_command", required=True)
    offline_manifest = offline_subcommands.add_parser("manifest", help="Classify capabilities for offline use.")
    offline_manifest.add_argument("--assume-offline", action="store_true", help="Report states as if the network were unavailable.")
    offline_manifest.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    offline_manifest.set_defaults(handler=run_offline_manifest)

    contracts = subcommands.add_parser("contracts", help="Inspect and validate the common governed contracts.")
    contracts_subcommands = contracts.add_subparsers(dest="contracts_command", required=True)
    contracts_list = contracts_subcommands.add_parser("list", help="List contract families and their schemas.")
    contracts_list.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    contracts_list.set_defaults(handler=run_contracts_list)
    contracts_validate = contracts_subcommands.add_parser("validate", help="Validate a JSON record against a contract kind.")
    contracts_validate.add_argument("kind", help="Record kind, e.g. citation_record or tool_call.")
    contracts_validate.add_argument("path", help="JSON file holding one record.")
    contracts_validate.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    contracts_validate.set_defaults(handler=run_contracts_validate)

    tools_audit = tools_subcommands.add_parser("audit", help="List tool runtime audit events.")
    tools_audit.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    tools_audit.set_defaults(handler=run_tools_audit)

    capabilities = subcommands.add_parser("capabilities", help="Inspect governed advanced capability contracts.")
    capabilities_subcommands = capabilities.add_subparsers(dest="capabilities_command", required=True)

    capability_contracts = capabilities_subcommands.add_parser(
        "contracts",
        help="List GIS, OCR, web browsing, coding, and transparency/objectivity capability contracts.",
    )
    capability_contracts.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    capability_contracts.set_defaults(handler=run_capability_contracts)

    capability_validate_gis = capabilities_subcommands.add_parser(
        "validate-gis-report",
        help="Validate a GIS receipt against the advanced capability output contract.",
    )
    capability_validate_gis.add_argument("report_path", type=Path, help="Path to a saved GIS report JSON file.")
    capability_validate_gis.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    capability_validate_gis.set_defaults(handler=run_capability_validate_gis_report)

    capability_validate_ocr = capabilities_subcommands.add_parser(
        "validate-ocr-report",
        help="Validate an OCR receipt against the state-of-the-art OCR output contract.",
    )
    capability_validate_ocr.add_argument("report_path", type=Path, help="Path to a saved OCR report JSON file.")
    capability_validate_ocr.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    capability_validate_ocr.set_defaults(handler=run_capability_validate_ocr_report)

    capability_validate_execution = capabilities_subcommands.add_parser(
        "validate-execution-report",
        help="Validate a skill execution artifact-lineage receipt against the transparency contract.",
    )
    capability_validate_execution.add_argument("report_path", type=Path, help="Path to a saved skill execution JSON file.")
    capability_validate_execution.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    capability_validate_execution.set_defaults(handler=run_capability_validate_execution_report)

    capability_validate_retrieval = capabilities_subcommands.add_parser(
        "validate-retrieval-output",
        help="Validate a saved retrieval result against the transparency contract.",
    )
    capability_validate_retrieval.add_argument("report_path", type=Path, help="Path to a saved retrieval result JSON file.")
    capability_validate_retrieval.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    capability_validate_retrieval.set_defaults(handler=run_capability_validate_retrieval_output)

    capability_validate_web = capabilities_subcommands.add_parser(
        "validate-web-snapshot",
        help="Validate a saved governed web snapshot against the transparency contract.",
    )
    capability_validate_web.add_argument("snapshot_path", type=Path, help="Path to a saved web snapshot JSON file.")
    capability_validate_web.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    capability_validate_web.set_defaults(handler=run_capability_validate_web_snapshot)

    capability_validate_coding = capabilities_subcommands.add_parser(
        "validate-coding-report",
        help="Validate a saved coding certification report against the transparency contract.",
    )
    capability_validate_coding.add_argument("report_path", type=Path, help="Path to a saved coding certification JSON file.")
    capability_validate_coding.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    capability_validate_coding.set_defaults(handler=run_capability_validate_coding_report)

    memory = subcommands.add_parser("memory", help="Manage explicit local assistant memory.")
    memory_subcommands = memory.add_subparsers(dest="memory_command", required=True)

    memory_list = memory_subcommands.add_parser("list", help="List saved memory items.")
    memory_list.add_argument("--active-only", action="store_true", help="Only show enabled memory items.")
    memory_list.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    memory_list.set_defaults(handler=run_memory_list)

    memory_remember = memory_subcommands.add_parser("remember", help="Save an explicit memory item.")
    memory_remember.add_argument("content", nargs="+", help="Memory content to save.")
    memory_remember.add_argument(
        "--kind",
        choices=["preference", "profile", "instruction", "fact"],
        default="preference",
        help="Memory item type.",
    )
    memory_remember.add_argument(
        "--scope",
        choices=["global", "workspace", "conversation"],
        default="global",
        help="Memory applicability scope. Workspace defaults to the active workspace; conversation requires --scope-id.",
    )
    memory_remember.add_argument("--scope-id", help="Explicit workspace profile ID or conversation ID for scoped memory.")
    memory_remember.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    memory_remember.set_defaults(handler=run_memory_remember)

    memory_enable = memory_subcommands.add_parser("enable", help="Enable one memory item.")
    memory_enable.add_argument("memory_id", help="Memory identifier.")
    memory_enable.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    memory_enable.set_defaults(handler=run_memory_enable)

    memory_disable = memory_subcommands.add_parser("disable", help="Disable one memory item without deleting it.")
    memory_disable.add_argument("memory_id", help="Memory identifier.")
    memory_disable.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    memory_disable.set_defaults(handler=run_memory_disable)

    memory_delete = memory_subcommands.add_parser("delete", help="Delete one memory item.")
    memory_delete.add_argument("memory_id", help="Memory identifier.")
    memory_delete.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    memory_delete.set_defaults(handler=run_memory_delete)

    memory_export = memory_subcommands.add_parser("export", help="Export all saved memory items.")
    memory_export.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    memory_export.set_defaults(handler=run_memory_export)

    security = subcommands.add_parser("security", help="Inspect production security readiness.")
    security_subcommands = security.add_subparsers(dest="security_command", required=True)

    security_status = security_subcommands.add_parser("status", help="Show local security profile status.")
    security_status.add_argument("--host", default=None, help="Optional bind host to evaluate.")
    security_status.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    security_status.set_defaults(handler=run_security_status)

    index = subcommands.add_parser("index", help="Inspect retrieval index health.")
    index_subcommands = index.add_subparsers(dest="index_command", required=True)

    index_status = index_subcommands.add_parser("status", help="Show local persistent index status.")
    index_status.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    index_status.set_defaults(handler=run_index_status)

    package_cmd = subcommands.add_parser("package", help="Inspect packaging and distribution readiness.")
    package_subcommands = package_cmd.add_subparsers(dest="package_command", required=True)

    package_status = package_subcommands.add_parser("status", help="Show packaging readiness without writing artifacts.")
    package_status.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    package_status.add_argument("--strict", action="store_true", help="Exit nonzero when warnings or failures are present.")
    package_status.set_defaults(handler=run_package_status)

    package_build = package_subcommands.add_parser("build", help="Build the governed source-release artifact bundle.")
    package_build.add_argument("--output-dir", type=Path, default=None, help="Directory for generated package artifacts.")
    package_build.add_argument("--allow-dirty", action="store_true", help="Allow artifact creation from a dirty worktree.")
    package_build.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    package_build.set_defaults(handler=run_package_build)

    package_verify = package_subcommands.add_parser("verify", help="Verify a governed source-release artifact manifest.")
    package_verify.add_argument("manifest", type=Path, help="Artifact manifest path to verify.")
    package_verify.add_argument("--require-current-head", action="store_true", help="Require manifest head_sha to match current Git HEAD.")
    package_verify.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    package_verify.set_defaults(handler=run_package_verify)

    package_macos_app = package_subcommands.add_parser(
        "macos-app",
        help="Build or verify the double-clickable local macOS Application bundle.",
    )
    package_macos_app.add_argument("--output-dir", type=Path, default=None, help="Directory where Mucaro AI.app should be built.")
    package_macos_app.add_argument("--verify", type=Path, help="Verify an existing .app bundle instead of building one.")
    package_macos_app.add_argument("--python-executable", help="Python executable to embed in the app launcher.")
    package_macos_app.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    package_macos_app.set_defaults(handler=run_package_macos_app)

    package_app_store_audit = package_subcommands.add_parser(
        "app-store-audit",
        help="Audit the Mac App Store security profile or one signed candidate bundle.",
    )
    package_app_store_audit.add_argument("--app", type=Path, help="Optional signed .app candidate to inspect.")
    package_app_store_audit.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    package_app_store_audit.add_argument(
        "--strict",
        action="store_true",
        help="Exit nonzero until external App Store signing, upload, and review gates are certified.",
    )
    package_app_store_audit.set_defaults(handler=run_package_app_store_audit)

    package_portable_runtime = package_subcommands.add_parser(
        "portable-runtime",
        help="Materialize or verify a hash-locked relocatable macOS Python runtime.",
    )
    package_portable_runtime.add_argument(
        "--manifest",
        type=Path,
        help=(
            "Runtime source manifest; defaults to the governed x86_64 macOS manifest. "
            "When supplied explicitly, the default output directory is derived from the manifest filename."
        ),
    )
    package_portable_runtime.add_argument(
        "--archive",
        type=Path,
        help="Optional predownloaded archive; its exact size and SHA-256 must match the source manifest.",
    )
    package_portable_runtime.add_argument(
        "--inspect-archive",
        type=Path,
        help=(
            "Inspect one runtime tar.gz without extraction or materialization; emits exact byte/hash, "
            "archive geometry, logical-member hash, and payload-multiset hash."
        ),
    )
    package_portable_runtime.add_argument(
        "--max-members",
        type=int,
        help=(
            "Inspection-only member ceiling; defaults to "
            f"{DEFAULT_INSPECT_MAX_MEMBERS} from the governed x86_64 runtime policy."
        ),
    )
    package_portable_runtime.add_argument(
        "--max-regular-bytes",
        type=int,
        help=(
            "Inspection-only regular-file byte ceiling; defaults to "
            f"{DEFAULT_INSPECT_MAX_REGULAR_BYTES} from the governed x86_64 runtime policy."
        ),
    )
    package_portable_runtime.add_argument(
        "--output-dir",
        type=Path,
        help="New runtime directory; defaults under data/exports/portable_runtimes.",
    )
    package_portable_runtime.add_argument(
        "--verify",
        type=Path,
        help="Verify an existing materialized runtime instead of creating one.",
    )
    package_portable_runtime.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    package_portable_runtime.set_defaults(handler=run_package_portable_runtime)

    package_portable_app = package_subcommands.add_parser(
        "portable-macos-app",
        help="Build or verify a macOS app containing a relocatable embedded runtime payload.",
    )
    package_portable_app.add_argument("--runtime-dir", type=Path, help="Prevalidated relocatable runtime tree to embed.")
    package_portable_app.add_argument(
        "--runtime-manifest",
        type=Path,
        help="Runtime source manifest; defaults to the governed x86_64 macOS manifest.",
    )
    package_portable_app.add_argument("--runtime-python", default="bin/python3", help="Runtime-relative Python executable path.")
    package_portable_app.add_argument("--output-dir", type=Path, default=None, help="Directory where the portable app should be built.")
    package_portable_app.add_argument("--verify", type=Path, help="Verify an existing portable .app bundle instead of building one.")
    package_portable_app.add_argument("--expected-head", help="Optional exact Git head expected in the portable manifest.")
    package_portable_app.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    package_portable_app.set_defaults(handler=run_package_portable_macos_app)

    package_portable_install = package_subcommands.add_parser(
        "portable-install",
        help="Install/reinstall or rollback a verified portable macOS app transactionally.",
    )
    package_portable_install.add_argument("action", choices=["install", "rollback"], help="Installation transaction to perform.")
    package_portable_install.add_argument("--source-app", type=Path, help="Verified portable app to install or reinstall.")
    package_portable_install.add_argument("--install-root", type=Path, required=True, help="Destination application directory.")
    package_portable_install.add_argument("--install-name", default="Mucaro AI.app", help="Installed application bundle name.")
    package_portable_install.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    package_portable_install.set_defaults(handler=run_package_portable_install)

    package_distribution_manifest = package_subcommands.add_parser(
        "distribution-manifest",
        help="Build or verify an operator-facing local distribution handoff manifest.",
    )
    package_distribution_manifest.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    package_distribution_manifest.add_argument(
        "--save",
        action="store_true",
        help="Write the distribution manifest under data/exports/distribution_manifests.",
    )
    package_distribution_manifest.add_argument("--output", type=Path, help="Optional JSON manifest path. Implies --save.")
    package_distribution_manifest.add_argument(
        "--verify",
        type=Path,
        help="Verify a saved distribution manifest instead of building a new one.",
    )
    package_distribution_manifest.add_argument(
        "--require-current-head",
        action="store_true",
        help="With --verify, require manifest head_sha to match current Git HEAD.",
    )
    package_distribution_manifest.add_argument(
        "--expected-sha256",
        help="With --verify, require the manifest file SHA-256 to match this value.",
    )
    package_distribution_manifest.set_defaults(handler=run_package_distribution_manifest)

    release = subcommands.add_parser("release", help="Inspect bounded release-state progress.")
    release_subcommands = release.add_subparsers(dest="release_command", required=True)

    release_state = release_subcommands.add_parser("state", help="Classify the current release path into explicit states.")
    release_state.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    release_state.add_argument("--strict", action="store_true", help="Exit nonzero until the governed release state is ready.")
    release_state.add_argument(
        "--include-github",
        action="store_true",
        help="Include read-only GitHub governance evidence when gh is available.",
    )
    release_state.add_argument(
        "--github-workflow",
        default="CI",
        help="GitHub Actions workflow name to use for hosted CI evidence with --include-github.",
    )
    release_state.set_defaults(handler=run_release_state)

    release_dashboard = release_subcommands.add_parser(
        "dashboard",
        help="Summarize current release readiness, handoff artifacts, receipts, and blockers.",
    )
    release_dashboard.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    release_dashboard.add_argument("--strict", action="store_true", help="Exit nonzero until the release dashboard is ready.")
    release_dashboard.add_argument(
        "--include-github",
        action="store_true",
        help="Include live GitHub governance diagnostics in the dashboard.",
    )
    release_dashboard.add_argument(
        "--github-workflow",
        default="CI",
        help="Primary GitHub Actions workflow name to inspect with --include-github.",
    )
    release_dashboard.add_argument(
        "--probe-workflow",
        default="CI Startup Probe",
        help="Manual-only startup probe workflow name to inspect with --include-github.",
    )
    release_dashboard.set_defaults(handler=run_release_dashboard)

    release_hosted_governance = release_subcommands.add_parser(
        "hosted-governance",
        help="Summarize hosted-governance blockers and exact remediation commands.",
    )
    release_hosted_governance.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    release_hosted_governance.add_argument("--strict", action="store_true", help="Exit nonzero until hosted governance is ready.")
    release_hosted_governance.add_argument(
        "--github-workflow",
        default="CI",
        help="Primary GitHub Actions workflow name to inspect.",
    )
    release_hosted_governance.add_argument(
        "--probe-workflow",
        default="CI Startup Probe",
        help="Manual-only startup probe workflow name to inspect.",
    )
    release_hosted_governance.set_defaults(handler=run_release_hosted_governance)

    release_incident_packet = release_subcommands.add_parser(
        "incident-packet",
        help="Build or verify a hosted-governance escalation packet.",
    )
    release_incident_packet.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    release_incident_packet.add_argument("--strict", action="store_true", help="Exit nonzero if the packet cannot be built or verified.")
    release_incident_packet.add_argument("--save", action="store_true", help="Write the incident packet under data/exports/hosted_incident_packets.")
    release_incident_packet.add_argument("--output", type=Path, help="Optional JSON artifact path. Implies --save.")
    release_incident_packet.add_argument("--verify", type=Path, help="Verify a saved incident packet instead of building one.")
    release_incident_packet.add_argument(
        "--require-current-head",
        action="store_true",
        help="With --verify, require the packet head_sha to match current Git HEAD.",
    )
    release_incident_packet.add_argument(
        "--expected-sha256",
        help="With --verify, require the packet artifact SHA-256 to match this value.",
    )
    release_incident_packet.add_argument(
        "--github-workflow",
        default="CI",
        help="Primary GitHub Actions workflow name to inspect.",
    )
    release_incident_packet.add_argument(
        "--probe-workflow",
        default="CI Startup Probe",
        help="Manual-only startup probe workflow name to inspect.",
    )
    release_incident_packet.set_defaults(handler=run_release_incident_packet)

    release_next_actions = release_subcommands.add_parser(
        "next-actions",
        help="Print the prioritized release runbook for the current head.",
    )
    release_next_actions.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    release_next_actions.add_argument("--strict", action="store_true", help="Exit nonzero until no release actions remain open.")
    release_next_actions.add_argument("--save", action="store_true", help="Write the runbook under data/exports/release_next_actions.")
    release_next_actions.add_argument("--output", type=Path, help="Optional JSON artifact path. Implies --save.")
    release_next_actions.add_argument("--verify", type=Path, help="Verify a saved runbook instead of building a new one.")
    release_next_actions.add_argument(
        "--require-current-head",
        action="store_true",
        help="With --verify, require the runbook head_sha to match current Git HEAD.",
    )
    release_next_actions.add_argument(
        "--expected-sha256",
        help="With --verify, require the runbook artifact SHA-256 to match this value.",
    )
    release_next_actions.add_argument(
        "--github-workflow",
        default="CI",
        help="Primary GitHub Actions workflow name to inspect.",
    )
    release_next_actions.add_argument(
        "--probe-workflow",
        default="CI Startup Probe",
        help="Manual-only startup probe workflow name to inspect.",
    )
    release_next_actions.set_defaults(handler=run_release_next_actions)

    release_handoff = release_subcommands.add_parser(
        "handoff",
        help="Save and verify the current-head release handoff artifact set.",
    )
    release_handoff.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    release_handoff.add_argument("--strict", action="store_true", help="Exit nonzero until the handoff is fully ready.")
    release_handoff.add_argument(
        "--refresh-certification",
        action="store_true",
        help="Run current-head local release, Python distribution, source artifact, and fresh-clone certifiers before saving handoff artifacts.",
    )
    release_handoff.add_argument(
        "--refresh-step",
        action="append",
        choices=RELEASE_HANDOFF_REFRESH_STEPS,
        default=[],
        help="Refresh one certifier step before handoff; repeat to select multiple steps. Implies --refresh-certification.",
    )
    release_handoff.add_argument(
        "--refresh-timeout-seconds",
        type=parse_non_negative_int,
        default=0,
        help="Per-certifier timeout in seconds for --refresh-certification; 0 disables the timeout.",
    )
    release_handoff.add_argument(
        "--github-workflow",
        default="CI",
        help="Primary GitHub Actions workflow name to inspect.",
    )
    release_handoff.add_argument(
        "--probe-workflow",
        default="CI Startup Probe",
        help="Manual-only startup probe workflow name to inspect.",
    )
    release_handoff.set_defaults(handler=run_release_handoff)

    release_support_bundle = release_subcommands.add_parser(
        "support-bundle",
        help="Build or verify a support-ready release evidence bundle.",
    )
    release_support_bundle.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    release_support_bundle.add_argument("--save", action="store_true", help="Write the support bundle under data/exports/support_bundles.")
    release_support_bundle.add_argument("--output", type=Path, help="Optional JSON artifact path. Implies --save.")
    release_support_bundle.add_argument("--verify", type=Path, help="Verify a saved support bundle instead of building one.")
    release_support_bundle.add_argument(
        "--require-current-head",
        action="store_true",
        help="With --verify, require the bundle head_sha to match current Git HEAD.",
    )
    release_support_bundle.add_argument(
        "--expected-sha256",
        help="With --verify, require the support bundle file SHA-256 to match this value.",
    )
    release_support_bundle.add_argument(
        "--github-workflow",
        default="CI",
        help="Primary GitHub Actions workflow name to inspect.",
    )
    release_support_bundle.add_argument(
        "--probe-workflow",
        default="CI Startup Probe",
        help="Manual-only startup probe workflow name to inspect.",
    )
    release_support_bundle.set_defaults(handler=run_release_support_bundle)

    release_governance = release_subcommands.add_parser(
        "governance-report",
        help="Build a current-head governance handoff report.",
    )
    release_governance.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    release_governance.add_argument("--strict", action="store_true", help="Exit nonzero until governed release state is ready.")
    release_governance.add_argument("--save", action="store_true", help="Write a JSON governance report artifact under data/exports/governance_reports.")
    release_governance.add_argument("--output", type=Path, help="Optional JSON artifact path. Implies --save.")
    release_governance.add_argument("--verify", type=Path, help="Verify a saved governance report artifact instead of building a new report.")
    release_governance.add_argument(
        "--require-current-head",
        action="store_true",
        help="With --verify, require the saved report head_sha to match current Git HEAD.",
    )
    release_governance.add_argument(
        "--expected-sha256",
        help="With --verify, require the artifact file SHA-256 to match this value.",
    )
    release_governance.add_argument(
        "--github-workflow",
        default="CI",
        help="Primary GitHub Actions workflow name to inspect.",
    )
    release_governance.add_argument(
        "--probe-workflow",
        default="CI Startup Probe",
        help="Manual-only startup probe workflow name to inspect.",
    )
    release_governance.set_defaults(handler=run_release_governance_report)

    release_receipts = release_subcommands.add_parser("receipts", help="List local release certification receipts.")
    release_receipts.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    release_receipts.add_argument("--current-head", action="store_true", help="Only show receipts for the current Git HEAD.")
    release_receipts.set_defaults(handler=run_release_receipts)

    release_receipt = release_subcommands.add_parser("receipt", help="Show one local release certification receipt.")
    release_receipt.add_argument("receipt_id", help="Receipt file stem or JSON filename under data/exports/release_receipts.")
    release_receipt.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    release_receipt.set_defaults(handler=run_release_receipt_show)

    release_scope = release_subcommands.add_parser(
        "scope", help="Validate the release scope manifest, ledgers and certification verdict."
    )
    release_scope_subcommands = release_scope.add_subparsers(dest="release_scope_command", required=True)
    release_scope_validate = release_scope_subcommands.add_parser(
        "validate", help="Validate manifest, acceptance ledger, DAG, blockers, contradictions and scope deltas."
    )
    release_scope_validate.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    release_scope_validate.set_defaults(handler=run_release_scope_validate)
    release_scope_status = release_scope_subcommands.add_parser(
        "status", help="Compute the release verdict under the terminal certification rule."
    )
    release_scope_status.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    release_scope_status.add_argument(
        "--write-doc", action="store_true", help="Regenerate the computed status block in docs/RELEASE_STATUS.md."
    )
    release_scope_status.set_defaults(handler=run_release_scope_status)
    release_scope_snapshot = release_scope_subcommands.add_parser(
        "snapshot", help="Capture a current-state snapshot (credential presence only, never values)."
    )
    release_scope_snapshot.add_argument("--output", help="Write to this path instead of the committed snapshot path.")
    release_scope_snapshot.add_argument("--pytest-summary", help="Recorded backend test result line, e.g. '663 passed'.")
    release_scope_snapshot.add_argument("--frontend-build", choices=["pass", "fail", "not_run"], default="not_run")
    release_scope_snapshot.add_argument("--connected-resource", action="append", default=[], help="Connected resource name.")
    release_scope_snapshot.add_argument("--boundary", action="append", default=[], help="Known architectural boundary.")
    release_scope_snapshot.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    release_scope_snapshot.set_defaults(handler=run_release_scope_snapshot)
    release_scope_freeze = release_scope_subcommands.add_parser(
        "freeze", help="Write an immutable ledger checkpoint used to detect silent scope loss."
    )
    release_scope_freeze.add_argument("label", help="Checkpoint label, e.g. 20260924T210000Z-baseline.")
    release_scope_freeze.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    release_scope_freeze.set_defaults(handler=run_release_scope_freeze)

    permissions = subcommands.add_parser("permissions", help="Manage user-directory access grants.")
    permissions_subcommands = permissions.add_subparsers(dest="permission_command", required=True)

    permissions_grant = permissions_subcommands.add_parser("grant", help="Grant access to a file's containing folder or a folder.")
    permissions_grant.add_argument("path", help="File or directory path to authorize.")
    permissions_grant.add_argument("--yes", action="store_true", help="Confirm the grant without an interactive prompt.")
    permissions_grant.add_argument("--reason", help="Optional reason recorded in the local permission ledger.")
    permissions_grant.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    permissions_grant.set_defaults(handler=run_permissions_grant)

    permissions_list = permissions_subcommands.add_parser("list", help="List directory access grants.")
    permissions_list.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    permissions_list.set_defaults(handler=run_permissions_list)

    permissions_check = permissions_subcommands.add_parser("check", help="Check whether a path is currently accessible.")
    permissions_check.add_argument("path", help="File or directory path to check.")
    permissions_check.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    permissions_check.set_defaults(handler=run_permissions_check)

    permissions_revoke = permissions_subcommands.add_parser("revoke", help="Revoke an exact directory access grant.")
    permissions_revoke.add_argument("path", help="File or directory path whose containing grant should be revoked.")
    permissions_revoke.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    permissions_revoke.set_defaults(handler=run_permissions_revoke)

    permissions_lease_list = permissions_subcommands.add_parser(
        "lease-list", help="List bounded run-scoped tool permission leases."
    )
    permissions_lease_list.add_argument("--run-id", help="Optional run ID filter.")
    permissions_lease_list.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    permissions_lease_list.set_defaults(handler=run_permissions_lease_list)

    permissions_lease_grant = permissions_subcommands.add_parser(
        "lease-grant", help="Grant a bounded run-scoped tool permission lease."
    )
    permissions_lease_grant.add_argument("run_id", help="Exact run ID the lease may authorize.")
    permissions_lease_grant.add_argument(
        "--scope",
        choices=["RUN_READ_ONLY", "EXACT_TOOLS", "TOOL_PREFIXES"],
        required=True,
        help="Lease scope class.",
    )
    permissions_lease_grant.add_argument("--tool", action="append", default=[], help="Exact tool name; repeatable for EXACT_TOOLS.")
    permissions_lease_grant.add_argument(
        "--tool-prefix", action="append", default=[], help="Tool-name prefix; repeatable for TOOL_PREFIXES."
    )
    permissions_lease_grant.add_argument("--workspace-root", help="Optional exact canonical repo_root binding.")
    permissions_lease_grant.add_argument(
        "--arguments-sha256",
        help="Optional exact tool-arguments SHA-256 binding; when present, only that argument set may consume the lease.",
    )
    permissions_lease_grant.add_argument("--allow-mutating", action="store_true", help="Permit mutation-capable tools inside the declared scope.")
    permissions_lease_grant.add_argument("--allow-network", action="store_true", help="Permit remote/network tools inside the declared scope.")
    permissions_lease_grant.add_argument("--ttl-seconds", type=int, default=3600, help="Lease lifetime in seconds (1..86400).")
    permissions_lease_grant.add_argument("--max-uses", type=int, default=64, help="Maximum approved tool calls (1..1000).")
    permissions_lease_grant.add_argument("--yes", action="store_true", help="Confirm the lease without an interactive prompt.")
    permissions_lease_grant.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    permissions_lease_grant.set_defaults(handler=run_permissions_lease_grant)

    permissions_lease_revoke = permissions_subcommands.add_parser(
        "lease-revoke", help="Revoke one exact run-scoped permission lease."
    )
    permissions_lease_revoke.add_argument("lease_id", help="Exact lease ID to revoke.")
    permissions_lease_revoke.add_argument("--yes", action="store_true", help="Confirm revocation without an interactive prompt.")
    permissions_lease_revoke.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    permissions_lease_revoke.set_defaults(handler=run_permissions_lease_revoke)

    plan = subcommands.add_parser("plan", help="Analyze a request with the Planning Gate.")
    plan.add_argument("request", nargs="+", help="Request to analyze.")
    plan.add_argument("--input", action="append", default=[], help="Available input, repeatable.")
    plan.add_argument("--approval-state", default="NOT_REQUESTED", help="Current approval state.")
    plan.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    plan.set_defaults(handler=run_plan)

    validate = subcommands.add_parser("validate", help="Validate project JSON artifacts.")
    validate.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
    validate.set_defaults(handler=run_validate)

    serve = subcommands.add_parser("serve", help="Start the local API server.")
    serve.add_argument("--host", default="127.0.0.1", help="Host interface to bind.")
    serve.add_argument("--port", type=parse_port, default=8000, help="Port to bind.")
    serve.add_argument("--reload", action="store_true", help="Restart when source files change.")
    serve.add_argument(
        "--model-api",
        action="store_true",
        help="Also start the model API for other applications on 127.0.0.1 (off by default; needs a model API key).",
    )
    serve.add_argument("--model-api-port", type=parse_port, default=None, help="Port for the model API. Default 11435.")
    serve.set_defaults(handler=run_serve)

    return parser


def emit_payload(payload: dict[str, Any], output_format: str) -> None:
    if output_format == "json":
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return
    status = payload.get("status") or payload.get("citation_status") or "OK"
    print(status)
    if status in {"CERTIFICATION_READY", "CERTIFICATION_WARN", "CERTIFICATION_FAIL"}:
        print(f"version={payload.get('version')}")
        print(f"project_root={payload.get('project_root')}")
        git = payload.get("git", {})
        if isinstance(git, dict):
            print(f"branch={git.get('branch')}")
            print(f"head_sha={git.get('head_sha')}")
            print(f"tags_at_head={','.join(git.get('tags_at_head', []))}")
            print(f"worktree_clean={git.get('worktree_clean')}")
            print(f"upstream={git.get('upstream')}")
        github = payload.get("github", {})
        if isinstance(github, dict) and github.get("enabled"):
            print(f"github_repo={github.get('repo')}")
            print(f"github_branch_protected={github.get('branch_protected')}")
            print(f"github_workflow={github.get('workflow')}")
            latest_ci = github.get("latest_ci")
            if isinstance(latest_ci, dict):
                print(f"github_latest_ci={latest_ci.get('status')}:{latest_ci.get('conclusion')}:{latest_ci.get('head_sha')}")
        for gate in payload.get("gates", []):
            detail = str(gate.get("detail")).replace("\n", "\\n")
            print(f"{gate.get('status')} {gate.get('name')} {detail}")
        for command in payload.get("next_commands", []):
            print(f"command={command}")
    elif status in {"GITHUB_ACTIONS_DIAGNOSTIC_OK", "GITHUB_ACTIONS_DIAGNOSTIC_WARN", "GITHUB_ACTIONS_DIAGNOSTIC_FAIL"}:
        print(f"repo={payload.get('repo')}")
        print(f"branch={payload.get('branch')}")
        print(f"head_sha={payload.get('head_sha')}")
        startup_blocker = payload.get("startup_blocker", {})
        if isinstance(startup_blocker, dict):
            print(f"startup_blocker_status={startup_blocker.get('status')}")
            causes = startup_blocker.get("suspected_causes", [])
            if isinstance(causes, list):
                print(f"startup_blocker_causes={','.join(str(cause) for cause in causes)}")
        for check in payload.get("checks", []):
            detail = str(check.get("detail")).replace("\n", "\\n")
            print(f"{check.get('status')} {check.get('name')} {detail}")
        runs = payload.get("runs", {})
        if isinstance(runs, dict):
            for run_name in ["ci", "startup_probe"]:
                run = runs.get(run_name)
                if isinstance(run, dict):
                    print(
                        f"run={run_name} id={run.get('database_id')} status={run.get('status')} "
                        f"conclusion={run.get('conclusion')} head_sha={run.get('head_sha')} "
                        f"jobs={run.get('jobs_count')} url={run.get('url')}"
                    )
        current_head_startup_runs = payload.get("current_head_startup_runs", [])
        if isinstance(current_head_startup_runs, list):
            for run in current_head_startup_runs:
                if isinstance(run, dict):
                    print(
                        f"current_head_startup_run id={run.get('database_id')} "
                        f"name={run.get('name')} event={run.get('event')} "
                        f"status={run.get('status')} conclusion={run.get('conclusion')} "
                        f"jobs={run.get('jobs_count')} url={run.get('url')}"
                    )
        check_suites = payload.get("check_suites", {})
        if isinstance(check_suites, dict):
            print(f"check_suites_total={check_suites.get('total_count')}")
            for suite in check_suites.get("suites", []):
                if isinstance(suite, dict):
                    print(
                        f"check_suite id={suite.get('id')} app={suite.get('app')} "
                        f"status={suite.get('status')} conclusion={suite.get('conclusion')} "
                        f"check_runs={suite.get('latest_check_runs_count')} url={suite.get('url')}"
                    )
        actions_permissions = payload.get("actions_permissions", {})
        if isinstance(actions_permissions, dict):
            print(f"actions_permissions_available={actions_permissions.get('available')}")
            print(f"actions_enabled={actions_permissions.get('enabled')}")
            print(f"allowed_actions={actions_permissions.get('allowed_actions')}")
            print(f"sha_pinning_required={actions_permissions.get('sha_pinning_required')}")
        workflow_permissions = payload.get("workflow_permissions", {})
        if isinstance(workflow_permissions, dict):
            print(f"workflow_permissions_available={workflow_permissions.get('available')}")
            print(f"default_workflow_permissions={workflow_permissions.get('default_workflow_permissions')}")
            print(f"can_approve_pull_request_reviews={workflow_permissions.get('can_approve_pull_request_reviews')}")
        billing = payload.get("billing", {})
        if isinstance(billing, dict):
            print(f"billing_available={billing.get('available')}")
            if billing.get("required_scope"):
                print(f"billing_required_scope={billing.get('required_scope')}")
            if billing.get("error"):
                billing_error = str(billing.get("error")).replace("\n", "\\n")
                print(f"billing_error={billing_error}")
        support_summary = payload.get("support_summary", {})
        if isinstance(support_summary, dict):
            print(f"support_classification={support_summary.get('classification')}")
            print(f"support_ci_run_id={support_summary.get('ci_run_id')}")
            print(f"support_startup_probe_run_id={support_summary.get('startup_probe_run_id')}")
            current_head_run_ids = support_summary.get("current_head_startup_run_ids", [])
            if isinstance(current_head_run_ids, list):
                print(f"support_current_head_startup_run_ids={','.join(str(run_id) for run_id in current_head_run_ids)}")
            print(f"support_actions_enabled={support_summary.get('actions_enabled')}")
            print(f"support_allowed_actions={support_summary.get('allowed_actions')}")
            print(f"support_default_workflow_permissions={support_summary.get('default_workflow_permissions')}")
            if support_summary.get("billing_required_scope"):
                print(f"support_billing_required_scope={support_summary.get('billing_required_scope')}")
            counts = support_summary.get("check_suite_counts", {})
            if isinstance(counts, dict):
                print(
                    "support_check_suite_counts="
                    f"github_actions={counts.get('github_actions')} "
                    f"zero_check_run_startup_failures={counts.get('github_actions_zero_check_run_startup_failures')} "
                    f"queued_external={counts.get('queued_external')}"
                )
        for action in payload.get("next_actions", []):
            print(f"next_action={action}")
    elif status in {"HOSTED_GOVERNANCE_READY", "HOSTED_GOVERNANCE_OPEN"}:
        print(f"project_root={payload.get('project_root')}")
        print(f"head_sha={payload.get('head_sha')}")
        print(f"tag_at_head={','.join(payload.get('tag_at_head', []))}")
        print(f"release_dashboard_status={payload.get('release_dashboard_status')}")
        print(f"release_state_status={payload.get('release_state_status')}")
        print(f"hosted_governance_status={payload.get('hosted_governance_status')}")
        print(f"github_actions_status={payload.get('github_actions_status')}")
        print(f"support_classification={payload.get('support_classification')}")
        print(f"ci_run_id={payload.get('ci_run_id')}")
        print(f"ci_run_url={payload.get('ci_run_url')}")
        print(f"startup_probe_run_id={payload.get('startup_probe_run_id')}")
        print(f"startup_probe_run_url={payload.get('startup_probe_run_url')}")
        current_head_run_ids = payload.get("current_head_startup_run_ids", [])
        if isinstance(current_head_run_ids, list):
            print(f"current_head_startup_run_ids={','.join(str(run_id) for run_id in current_head_run_ids)}")
        print(f"ci_jobs_count={payload.get('ci_jobs_count')}")
        print(f"startup_probe_jobs_count={payload.get('startup_probe_jobs_count')}")
        print(f"actions_enabled={payload.get('actions_enabled')}")
        print(f"allowed_actions={payload.get('allowed_actions')}")
        print(f"default_workflow_permissions={payload.get('default_workflow_permissions')}")
        print(f"billing_available={payload.get('billing_available')}")
        if payload.get("billing_required_scope"):
            print(f"billing_required_scope={payload.get('billing_required_scope')}")
        print(f"branch_protection_available={payload.get('branch_protection_available')}")
        counts = payload.get("counts", {})
        if isinstance(counts, dict):
            print(
                "counts="
                f"pass:{counts.get('pass')} "
                f"open:{counts.get('open')} "
                f"blocked:{counts.get('blocked')} "
                f"fail:{counts.get('fail')} "
                f"unverified:{counts.get('unverified')} "
                f"total:{counts.get('total')}"
            )
        startup_blocker = payload.get("startup_blocker", {})
        if isinstance(startup_blocker, dict):
            print(f"startup_blocker_status={startup_blocker.get('status')}")
            causes = startup_blocker.get("suspected_causes", [])
            if isinstance(causes, list):
                print(f"startup_blocker_causes={','.join(str(cause) for cause in causes)}")
        support_bundle = payload.get("support_bundle", {})
        if isinstance(support_bundle, dict):
            print(f"support_bundle_status={support_bundle.get('status')}")
            print(f"support_bundle_path={support_bundle.get('path')}")
        for step in payload.get("steps", []):
            if isinstance(step, dict):
                evidence = str(step.get("evidence")).replace("\n", "\\n")
                print(
                    f"{step.get('status')} {step.get('step_id')} "
                    f"owner={step.get('owner')} evidence={evidence} command={step.get('command')}"
                )
        for action in payload.get("next_actions", []):
            print(f"next_action={action}")
    elif status in {
        "HOSTED_INCIDENT_PACKET_READY",
        "HOSTED_INCIDENT_PACKET_FAILED",
        "HOSTED_INCIDENT_PACKET_NOT_REQUIRED",
        "HOSTED_INCIDENT_PACKET_VERIFIED",
        "HOSTED_INCIDENT_PACKET_VERIFY_FAILED",
    }:
        print(f"project_root={payload.get('project_root')}")
        print(f"head_sha={payload.get('head_sha')}")
        if payload.get("current_head"):
            print(f"current_head={payload.get('current_head')}")
        print(f"case_status={payload.get('case_status')}")
        print(f"hosted_governance_status={payload.get('hosted_governance_status')}")
        print(f"support_classification={payload.get('support_classification')}")
        current_head_run_ids = payload.get("current_head_startup_run_ids", [])
        if isinstance(current_head_run_ids, list):
            print(f"current_head_startup_run_ids={','.join(str(run_id) for run_id in current_head_run_ids)}")
        export = payload.get("export")
        if isinstance(export, dict):
            print(f"export_path={export.get('path')}")
            print(f"export_sha256={export.get('sha256')}")
            print(f"export_size_bytes={export.get('size_bytes')}")
        artifact = payload.get("artifact")
        if isinstance(artifact, dict):
            print(f"artifact_path={artifact.get('path')}")
            print(f"artifact_sha256={artifact.get('sha256')}")
            print(f"artifact_size_bytes={artifact.get('size_bytes')}")
            print(f"artifact_schema_version={artifact.get('schema_version')}")
            print(f"artifact_created_utc={artifact.get('created_utc')}")
        for line in payload.get("copy_lines", []):
            print(f"incident_copy={line}")
        for command in payload.get("diagnostic_commands", []):
            print(f"diagnostic_command={command}")
        for check in payload.get("checks", []):
            if isinstance(check, dict):
                detail = str(check.get("detail")).replace("\n", "\\n")
                print(f"{check.get('status')} {check.get('name')} {detail}")
    elif status in {"RELEASE_NEXT_ACTIONS_READY", "RELEASE_NEXT_ACTIONS_OPEN"}:
        print(f"project_root={payload.get('project_root')}")
        print(f"head_sha={payload.get('head_sha')}")
        print(f"tag_at_head={','.join(payload.get('tag_at_head', []))}")
        print(f"release_dashboard_status={payload.get('release_dashboard_status')}")
        print(f"release_state_status={payload.get('release_state_status')}")
        print(f"github_actions_status={payload.get('github_actions_status')}")
        print(f"hosted_governance_status={payload.get('hosted_governance_status')}")
        print(f"support_classification={payload.get('support_classification')}")
        print(f"ci_run_id={payload.get('ci_run_id')}")
        print(f"ci_run_url={payload.get('ci_run_url')}")
        print(f"startup_probe_run_id={payload.get('startup_probe_run_id')}")
        print(f"startup_probe_run_url={payload.get('startup_probe_run_url')}")
        current_head_run_ids = payload.get("current_head_startup_run_ids", [])
        if isinstance(current_head_run_ids, list):
            print(f"current_head_startup_run_ids={','.join(str(run_id) for run_id in current_head_run_ids)}")
        counts = payload.get("counts", {})
        if isinstance(counts, dict):
            print(
                "counts="
                f"open:{counts.get('open')} "
                f"total:{counts.get('total')}"
            )
        artifacts = payload.get("artifact_paths", {})
        if isinstance(artifacts, dict):
            for artifact_id in ["distribution_manifest", "governance_report", "support_bundle"]:
                print(f"artifact_{artifact_id}={artifacts.get(artifact_id)}")
        export = payload.get("export")
        if isinstance(export, dict):
            print(f"export_path={export.get('path')}")
            print(f"export_sha256={export.get('sha256')}")
            print(f"export_size_bytes={export.get('size_bytes')}")
        for command in payload.get("verification_commands", []):
            print(f"verify_command={command}")
        support_copy = payload.get("support_copy")
        if isinstance(support_copy, dict):
            print(f"support_copy_title={support_copy.get('title')}")
            for line in support_copy.get("copy_lines", []):
                print(f"support_copy={line}")
        for action in payload.get("actions", []):
            if isinstance(action, dict):
                evidence = str(action.get("evidence")).replace("\n", "\\n")
                print(
                    f"{action.get('status')} priority={action.get('priority')} "
                    f"action={action.get('action_id')} owner={action.get('owner')} "
                    f"evidence={evidence} command={action.get('command')}"
                )
    elif status in {"RELEASE_NEXT_ACTIONS_VERIFIED", "RELEASE_NEXT_ACTIONS_VERIFY_FAILED"}:
        print(f"project_root={payload.get('project_root')}")
        print(f"head_sha={payload.get('head_sha')}")
        if payload.get("current_head"):
            print(f"current_head={payload.get('current_head')}")
        print(f"runbook_status={payload.get('runbook_status')}")
        artifact = payload.get("artifact")
        if isinstance(artifact, dict):
            print(f"artifact_path={artifact.get('path')}")
            print(f"artifact_sha256={artifact.get('sha256')}")
            print(f"artifact_size_bytes={artifact.get('size_bytes')}")
            print(f"artifact_schema_version={artifact.get('schema_version')}")
            print(f"artifact_created_utc={artifact.get('created_utc')}")
        for check in payload.get("checks", []):
            detail = str(check.get("detail")).replace("\n", "\\n")
            print(f"{check.get('status')} {check.get('name')} {detail}")
    elif status in {"RELEASE_HANDOFF_READY", "RELEASE_HANDOFF_OPEN", "RELEASE_HANDOFF_FAILED"}:
        print(f"project_root={payload.get('project_root')}")
        print(f"head_sha={payload.get('head_sha')}")
        print(f"tag_at_head={','.join(payload.get('tag_at_head', []))}")
        print(f"hosted_governance_status={payload.get('hosted_governance_status')}")
        print(f"release_dashboard_status={payload.get('release_dashboard_status')}")
        print(f"release_state_status={payload.get('release_state_status')}")
        print(f"github_actions_status={payload.get('github_actions_status')}")
        counts = payload.get("counts", {})
        if isinstance(counts, dict):
            print(
                "counts="
                f"pass:{counts.get('pass')} "
                f"open:{counts.get('open')} "
                f"fail:{counts.get('fail')} "
                f"total:{counts.get('total')}"
            )
        receipts = payload.get("current_head_receipts_summary", {})
        if isinstance(receipts, dict):
            print(f"receipt_count={receipts.get('total')}")
            print(f"receipt_valid={receipts.get('valid')}")
            print(f"receipt_invalid={receipts.get('invalid')}")
        refresh = payload.get("certification_refresh")
        if isinstance(refresh, dict):
            print(f"certification_refresh_requested={refresh.get('requested')}")
            print(f"certification_refresh_status={refresh.get('status')}")
            print(f"certification_refresh_timeout_seconds={refresh.get('timeout_seconds')}")
            print(f"certification_refresh_elapsed_seconds={refresh.get('total_elapsed_seconds')}")
            log = refresh.get("log")
            if isinstance(log, dict):
                print(f"certification_refresh_log={log.get('path')}")
                print(f"certification_refresh_log_sha256={log.get('sha256')}")
            for slowest in refresh.get("slowest_steps", []):
                if isinstance(slowest, dict):
                    detail = str(slowest.get("detail")).replace("\n", "\\n")
                    print(
                        f"certification_refresh_slowest_step={slowest.get('step_id')} "
                        f"status={slowest.get('status')} "
                        f"elapsed_seconds={slowest.get('elapsed_seconds')} detail={detail}"
                    )
            for step in refresh.get("steps", []):
                if isinstance(step, dict):
                    detail = str(step.get("detail")).replace("\n", "\\n")
                    print(
                        f"certification_refresh_step={step.get('status')} "
                        f"{step.get('step_id')} returncode={step.get('returncode')} "
                        f"elapsed_seconds={step.get('elapsed_seconds')} detail={detail}"
                    )
        artifacts = payload.get("artifacts", {})
        if isinstance(artifacts, dict):
            for artifact_id in ["distribution_manifest", "governance_report", "support_bundle", "next_actions"]:
                artifact = artifacts.get(artifact_id)
                if isinstance(artifact, dict):
                    print(f"artifact_{artifact_id}={artifact.get('path')}")
                    print(f"artifact_{artifact_id}_sha256={artifact.get('sha256')}")
        for check in payload.get("checks", []):
            detail = str(check.get("detail")).replace("\n", "\\n")
            print(f"{check.get('status')} {check.get('name')} {detail}")
        for command in payload.get("verification_commands", []):
            print(f"verify_command={command}")
    elif status in {"RETRIEVAL_EVAL_OK", "RETRIEVAL_EVAL_FAILED"}:
        print(f"fixture={payload.get('fixture')}")
        counts = payload.get("counts", {})
        if isinstance(counts, dict):
            print(f"chunks={counts.get('chunks')}")
            print(f"queries={counts.get('queries')}")
            if "positive_queries" in counts:
                print(f"positive_queries={counts.get('positive_queries')}")
            if "no_context_queries" in counts:
                print(f"no_context_queries={counts.get('no_context_queries')}")
            if "expected_bindings" in counts:
                print(f"expected_bindings={counts.get('expected_bindings')}")
            if "distractor_bindings" in counts:
                print(f"distractor_bindings={counts.get('distractor_bindings')}")
            if "distractor_queries" in counts:
                print(f"distractor_queries={counts.get('distractor_queries')}")
            if "source_ids" in counts:
                print(f"source_ids={counts.get('source_ids')}")
            if "source_formats" in counts:
                print(f"source_formats={counts.get('source_formats')}")
            if "multi_binding_queries" in counts:
                print(f"multi_binding_queries={counts.get('multi_binding_queries')}")
            if "query_categories" in counts:
                print(f"query_categories={counts.get('query_categories')}")
            print(f"strategies={counts.get('strategies')}")
        fixture_validation = payload.get("fixture_validation", {})
        if isinstance(fixture_validation, dict):
            print(f"fixture_validation={fixture_validation.get('status')}")
            for check in fixture_validation.get("checks", []):
                detail = str(check.get("detail")).replace("\n", "\\n")
                print(f"{check.get('status')} {check.get('name')} {detail}")
        print(f"min_hybrid_recall={payload.get('min_hybrid_recall')}")
        print(f"min_no_context_accuracy={payload.get('min_no_context_accuracy')}")
        print(f"min_semantic_recall={payload.get('min_semantic_recall')}")
        print(f"min_semantic_no_context={payload.get('min_semantic_no_context')}")
        print(f"min_hybrid_precision={payload.get('min_hybrid_precision')}")
        print(f"min_semantic_precision={payload.get('min_semantic_precision')}")
        print(f"min_expected_binding_recall={payload.get('min_expected_binding_recall')}")
        print(f"min_multi_binding_full_hit={payload.get('min_multi_binding_full_hit')}")
        print(f"min_distractor_free_rate={payload.get('min_distractor_free_rate')}")
        print(f"min_category_recall={payload.get('min_category_recall')}")
        print(f"min_category_binding_recall={payload.get('min_category_binding_recall')}")
        print(f"min_source_formats={payload.get('min_source_formats')}")
        for line in format_retrieval_eval_text(payload)[:-1]:
            print(line)
    elif status in {"RETRIEVAL_QUALITY_CERT_OK", "RETRIEVAL_QUALITY_CERT_FAILED"}:
        for line in format_retrieval_quality_certification_text(payload)[:-1]:
            print(line)
    elif status in {"ANSWER_TRACE_EVAL_OK", "ANSWER_TRACE_EVAL_FAILED"}:
        for line in format_answer_trace_eval_text(payload)[:-1]:
            print(line)
    elif status in {"GIS_EVAL_OK", "GIS_EVAL_FAILED"}:
        for line in format_gis_eval_text(payload)[:-1]:
            print(line)
    elif status in {"GIS_QUALITY_CERT_OK", "GIS_QUALITY_CERT_FAILED"}:
        for line in format_gis_quality_certification_text(payload)[:-1]:
            print(line)
    elif status in {"ANSWER_TRACE_QUALITY_CERT_OK", "ANSWER_TRACE_QUALITY_CERT_FAILED"}:
        for line in format_answer_trace_quality_certification_text(payload)[:-1]:
            print(line)
    elif status in {"PACKAGE_READY", "PACKAGE_WARN", "PACKAGE_FAIL"}:
        print(f"project_root={payload.get('project_root')}")
        python_package = payload.get("python_package", {})
        frontend_package = payload.get("frontend_package", {})
        if isinstance(python_package, dict):
            print(f"python_package={python_package.get('name')}:{python_package.get('version')}")
            print(f"cli_entrypoint={python_package.get('entrypoint')}")
        if isinstance(frontend_package, dict):
            print(f"frontend_package={frontend_package.get('name')}:{frontend_package.get('version')}")
        for check in payload.get("checks", []):
            detail = str(check.get("detail")).replace("\n", "\\n")
            print(f"{check.get('status')} {check.get('name')} {detail}")
        for command in payload.get("next_commands", []):
            print(f"command={command}")
    elif status in {
        "MAC_APP_STORE_READINESS_FAIL",
        "MAC_APP_STORE_READINESS_OPEN",
        "MAC_APP_STORE_CANDIDATE_PROVISIONAL",
    }:
        print(f"schema_version={payload.get('schema_version')}")
        print(f"project_root={payload.get('project_root')}")
        print(f"profile_path={payload.get('profile_path')}")
        print(f"profile_state={payload.get('profile_state')}")
        print(f"candidate_scope={payload.get('candidate_scope')}")
        counts = payload.get("counts", {})
        if isinstance(counts, dict):
            print(
                "counts="
                f"pass:{counts.get('pass')} "
                f"open:{counts.get('open')} "
                f"blocked:{counts.get('blocked')} "
                f"fail:{counts.get('fail')} "
                f"total:{counts.get('total')}"
            )
        for check in payload.get("checks", []):
            if isinstance(check, dict):
                detail = str(check.get("detail")).replace("\n", "\\n")
                print(f"{check.get('status')} {check.get('name')} {detail}")
        for gate in payload.get("external_gates", []):
            if isinstance(gate, dict):
                print(f"external_gate={gate.get('state')}:{gate.get('id')}:{gate.get('title')}")
        external_gate_counts = payload.get("external_gate_counts", {})
        if isinstance(external_gate_counts, dict):
            print(
                "external_gate_counts="
                f"pass:{external_gate_counts.get('pass')} "
                f"open:{external_gate_counts.get('open')} "
                f"blocked:{external_gate_counts.get('blocked')} "
                f"fail:{external_gate_counts.get('fail')} "
                f"total:{external_gate_counts.get('total')}"
            )
        for nonclaim in payload.get("explicit_nonclaims", []):
            print(f"nonclaim={nonclaim}")
        for step in payload.get("next_steps", []):
            print(f"next_step={step}")
    elif status in {"ADVANCED_CAPABILITY_CONTRACTS_READY", "ADVANCED_CAPABILITY_CONTRACTS_FAILED"}:
        print(f"schema_version={payload.get('schema_version')}")
        print(f"contract_count={payload.get('contract_count')}")
        print(f"complete_contract_count={payload.get('complete_contract_count')}")
        states = payload.get("implementation_states", {})
        if isinstance(states, dict):
            print("implementation_states=" + ",".join(f"{key}:{value}" for key, value in sorted(states.items())))
        for contract in payload.get("contracts", []):
            if isinstance(contract, dict):
                print(
                    f"{contract.get('contract_status')} "
                    f"{contract.get('implementation_status')} "
                    f"{contract.get('capability_id')}"
                )
        print(f"next_step={payload.get('next_step')}")
    elif status in {"CAPABILITY_OUTPUT_CONTRACT_OK", "CAPABILITY_OUTPUT_CONTRACT_FAILED"}:
        print(f"schema_version={payload.get('schema_version')}")
        print(f"capability_id={payload.get('capability_id')}")
        print(f"report_path={payload.get('report_path')}")
        print(f"report_status={payload.get('report_status')}")
        print(f"operation={payload.get('operation')}")
        counts = payload.get("counts", {})
        if isinstance(counts, dict):
            print(f"pass={counts.get('pass')}")
            print(f"fail={counts.get('fail')}")
            print(f"total={counts.get('total')}")
        for check in payload.get("checks", []):
            if isinstance(check, dict):
                detail = str(check.get("detail")).replace("\n", "\\n")
                print(f"{check.get('status')} {check.get('name')} {detail}")
    elif status in {"PACKAGE_ARTIFACT_READY", "PACKAGE_ARTIFACT_BLOCKED", "PACKAGE_ARTIFACT_VERIFIED", "PACKAGE_ARTIFACT_VERIFY_FAILED"}:
        print(f"project_root={payload.get('project_root')}")
        if payload.get("output_dir"):
            print(f"output_dir={payload.get('output_dir')}")
        if payload.get("manifest_path"):
            print(f"manifest_path={payload.get('manifest_path')}")
        for check in payload.get("checks", []):
            detail = str(check.get("detail")).replace("\n", "\\n")
            print(f"{check.get('status')} {check.get('name')} {detail}")
        artifact = payload.get("artifact")
        if isinstance(artifact, dict):
            print(f"artifact_path={artifact.get('path')}")
            print(f"artifact_sha256={artifact.get('sha256')}")
            print(f"artifact_size_bytes={artifact.get('size_bytes')}")
        manifest = payload.get("manifest")
        if isinstance(manifest, dict):
            if manifest.get("path"):
                print(f"manifest_path={manifest.get('path')}")
            if manifest.get("sha256"):
                print(f"manifest_sha256={manifest.get('sha256')}")
            print(f"manifest_member_count={manifest.get('member_count')}")
    elif status in {"MACOS_APP_BUNDLE_READY", "MACOS_APP_BUNDLE_FAILED", "MACOS_APP_BUNDLE_VERIFIED", "MACOS_APP_BUNDLE_VERIFY_FAILED"}:
        print(status)
        print(f"schema_version={payload.get('schema_version')}")
        print(f"project_root={payload.get('project_root')}")
        print(f"app_path={payload.get('app_path')}")
        print(f"head_sha={payload.get('head_sha')}")
        receipt = payload.get("receipt")
        if isinstance(receipt, dict):
            print(f"receipt_path={receipt.get('path')}")
            print(f"receipt_sha256={receipt.get('sha256')}")
        executable = payload.get("executable")
        if isinstance(executable, dict):
            print(f"executable_path={executable.get('path')}")
            print(f"executable_sha256={executable.get('sha256')}")
            print(f"executable_mode={executable.get('mode')}")
        for check in payload.get("checks", []):
            if isinstance(check, dict):
                detail = str(check.get("detail")).replace("\n", "\\n")
                print(f"{check.get('status')} {check.get('name')} {detail}")
    elif status in {
        "DISTRIBUTION_MANIFEST_READY",
        "DISTRIBUTION_MANIFEST_FAILED",
        "DISTRIBUTION_MANIFEST_VERIFIED",
        "DISTRIBUTION_MANIFEST_VERIFY_FAILED",
    }:
        print(f"project_root={payload.get('project_root')}")
        print(f"head_sha={payload.get('head_sha')}")
        print(f"hosted_governance_status={payload.get('hosted_governance_status')}")
        if payload.get("manifest_path"):
            print(f"manifest_path={payload.get('manifest_path')}")
        export = payload.get("export")
        if isinstance(export, dict):
            print(f"export_path={export.get('path')}")
            print(f"export_sha256={export.get('sha256')}")
            print(f"export_size_bytes={export.get('size_bytes')}")
        artifact = payload.get("artifact")
        if isinstance(artifact, dict):
            print(f"manifest_sha256={artifact.get('sha256')}")
            print(f"manifest_size_bytes={artifact.get('size_bytes')}")
        for check in payload.get("checks", []):
            detail = str(check.get("detail")).replace("\n", "\\n")
            print(f"{check.get('status')} {check.get('name')} {detail}")
        artifacts = payload.get("artifacts", {})
        if isinstance(artifacts, dict):
            for name, summary in sorted(artifacts.items()):
                if isinstance(summary, dict):
                    print(f"artifact:{name}={summary.get('path')} sha256={summary.get('sha256')}")
        for command in payload.get("next_commands", []):
            print(f"command={command}")
    elif status in {"RELEASE_STATE_READY", "RELEASE_STATE_OPEN"}:
        print(f"current_state={payload.get('current_state')}")
        print(f"highest_local_state={payload.get('highest_local_state')}")
        print(f"include_github={payload.get('include_github')}")
        git_payload = payload.get("git", {})
        if isinstance(git_payload, dict):
            print(f"head_sha={git_payload.get('head_sha')}")
            print(f"worktree_clean={git_payload.get('worktree_clean')}")
            print(f"upstream={git_payload.get('upstream')}")
        for state in payload.get("states", []):
            detail = str(state.get("evidence")).replace("\n", "\\n")
            print(f"{state.get('status')} {state.get('state')} {detail}")
        for command in payload.get("next_commands", []):
            print(f"command={command}")
    elif status in {"COMPLETION_AUDIT_READY", "COMPLETION_AUDIT_OPEN", "COMPLETION_AUDIT_BLOCKED", "COMPLETION_AUDIT_FAIL"}:
        print(f"current_state={payload.get('current_state')}")
        print(f"highest_local_state={payload.get('highest_local_state')}")
        print(f"include_github={payload.get('include_github')}")
        print(f"readiness_percent={payload.get('readiness_percent')}")
        print(f"head_sha={payload.get('head_sha')}")
        print(f"release_state_status={payload.get('release_state_status')}")
        print(f"release_dashboard_status={payload.get('release_dashboard_status')}")
        print(f"hosted_governance_status={payload.get('hosted_governance_status')}")
        counts = payload.get("counts", {})
        if isinstance(counts, dict):
            print(
                "counts="
                f"pass:{counts.get('pass')} "
                f"open:{counts.get('open')} "
                f"blocked:{counts.get('blocked')} "
                f"fail:{counts.get('fail')} "
                f"unverified:{counts.get('unverified')} "
                f"total:{counts.get('total')}"
            )
        receipt_summary = payload.get("current_head_receipts_summary", {})
        if isinstance(receipt_summary, dict):
            print(f"receipt_count={receipt_summary.get('total')}")
            print(f"receipt_valid={receipt_summary.get('valid')}")
            print(f"receipt_invalid={receipt_summary.get('invalid')}")
        for requirement in payload.get("requirements", []):
            if isinstance(requirement, dict):
                evidence = str(requirement.get("evidence")).replace("\n", "\\n")
                print(f"{requirement.get('status')} {requirement.get('requirement_id')} {evidence}")
        for blocker in payload.get("blockers", []):
            print(f"blocker={blocker}")
        for command in payload.get("next_commands", []):
            print(f"command={command}")
    elif status in {"GOVERNANCE_REPORT_READY", "GOVERNANCE_REPORT_OPEN"}:
        print(f"current_state={payload.get('current_state')}")
        print(f"head_sha={payload.get('head_sha')}")
        print(f"tag_at_head={','.join(payload.get('tags_at_head', []))}")
        print(f"product_audit_status={payload.get('product_audit_status')}")
        print(f"package_status={payload.get('package_status')}")
        print(f"release_state_status={payload.get('release_state_status')}")
        print(f"github_actions_status={payload.get('github_actions_status')}")
        export = payload.get("export")
        if isinstance(export, dict):
            print(f"export_path={export.get('path')}")
            print(f"export_sha256={export.get('sha256')}")
            print(f"export_size_bytes={export.get('size_bytes')}")
        receipt_summary = payload.get("current_head_receipts_summary", {})
        if isinstance(receipt_summary, dict):
            print(f"receipt_count={receipt_summary.get('total')}")
            print(f"receipt_valid={receipt_summary.get('valid')}")
            print(f"receipt_invalid={receipt_summary.get('invalid')}")
        startup_blocker = payload.get("startup_blocker", {})
        if isinstance(startup_blocker, dict):
            print(f"startup_blocker_status={startup_blocker.get('status')}")
            causes = startup_blocker.get("suspected_causes", [])
            if isinstance(causes, list):
                print(f"startup_blocker_causes={','.join(str(cause) for cause in causes)}")
        support_summary = payload.get("github_support_summary", {})
        if isinstance(support_summary, dict):
            print(f"github_support_classification={support_summary.get('classification')}")
            print(f"github_support_ci_run_id={support_summary.get('ci_run_id')}")
            print(f"github_support_startup_probe_run_id={support_summary.get('startup_probe_run_id')}")
            counts = support_summary.get("check_suite_counts", {})
            if isinstance(counts, dict):
                print(
                    "github_support_check_suite_counts="
                    f"github_actions={counts.get('github_actions')} "
                    f"zero_check_run_startup_failures={counts.get('github_actions_zero_check_run_startup_failures')} "
                    f"queued_external={counts.get('queued_external')}"
                )
        github_evidence = payload.get("github_governance_evidence")
        if github_evidence:
            github_evidence_text = str(github_evidence).replace("\n", "\\n")
            print(f"github_governance_evidence={github_evidence_text}")
        for receipt in payload.get("current_head_receipts", []):
            if isinstance(receipt, dict):
                print(
                    f"receipt={receipt.get('receipt_id')} {receipt.get('receipt_type')} "
                    f"{receipt.get('status')} {receipt.get('file_sha256')}"
                )
        for command in payload.get("next_commands", []):
            print(f"command={command}")
        for action in payload.get("next_actions", []):
            print(f"next_action={action}")
    elif status in {"GOVERNANCE_REPORT_VERIFIED", "GOVERNANCE_REPORT_VERIFY_FAILED"}:
        print(f"project_root={payload.get('project_root')}")
        print(f"head_sha={payload.get('head_sha')}")
        if payload.get("current_head"):
            print(f"current_head={payload.get('current_head')}")
        artifact = payload.get("artifact")
        if isinstance(artifact, dict):
            print(f"artifact_path={artifact.get('path')}")
            print(f"artifact_sha256={artifact.get('sha256')}")
            print(f"artifact_size_bytes={artifact.get('size_bytes')}")
            print(f"artifact_schema_version={artifact.get('schema_version')}")
            print(f"artifact_created_utc={artifact.get('created_utc')}")
        for check in payload.get("checks", []):
            detail = str(check.get("detail")).replace("\n", "\\n")
            print(f"{check.get('status')} {check.get('name')} {detail}")
    elif status in {"RELEASE_DASHBOARD_READY", "RELEASE_DASHBOARD_OPEN", "RELEASE_DASHBOARD_FAIL"}:
        print(f"current_state={payload.get('current_state')}")
        print(f"head_sha={payload.get('head_sha')}")
        print(f"tag_at_head={','.join(payload.get('tags_at_head', []))}")
        print(f"release_state_status={payload.get('release_state_status')}")
        print(f"distribution_manifest_status={payload.get('distribution_manifest_status')}")
        print(f"governance_report_status={payload.get('governance_report_status')}")
        print(f"github_actions_status={payload.get('github_actions_status')}")
        print(f"remote_branch_status={payload.get('remote_branch_status')}")
        print(f"hosted_governance_status={payload.get('hosted_governance_status')}")
        receipt_summary = payload.get("current_head_receipts_summary", {})
        if isinstance(receipt_summary, dict):
            print(f"receipt_count={receipt_summary.get('total')}")
            print(f"receipt_valid={receipt_summary.get('valid')}")
            print(f"receipt_invalid={receipt_summary.get('invalid')}")
        for check in payload.get("checks", []):
            detail = str(check.get("detail")).replace("\n", "\\n")
            print(f"{check.get('status')} {check.get('name')} {detail}")
        for blocker in payload.get("blockers", []):
            print(f"blocker={blocker}")
        for command in payload.get("next_commands", []):
            print(f"command={command}")
    elif status in {"SUPPORT_BUNDLE_READY", "SUPPORT_BUNDLE_FAILED", "SUPPORT_BUNDLE_VERIFIED", "SUPPORT_BUNDLE_VERIFY_FAILED"}:
        print(f"project_root={payload.get('project_root')}")
        print(f"head_sha={payload.get('head_sha')}")
        print(f"case_status={payload.get('case_status')}")
        print(f"dashboard_status={payload.get('dashboard_status')}")
        print(f"support_classification={payload.get('support_classification')}")
        print(f"github_actions_status={payload.get('github_actions_status')}")
        if payload.get("artifact_path"):
            print(f"artifact_path={payload.get('artifact_path')}")
        export = payload.get("export")
        if isinstance(export, dict):
            print(f"export_path={export.get('path')}")
            print(f"export_sha256={export.get('sha256')}")
            print(f"export_size_bytes={export.get('size_bytes')}")
        artifact = payload.get("artifact")
        if isinstance(artifact, dict):
            print(f"artifact_sha256={artifact.get('sha256')}")
            print(f"artifact_size_bytes={artifact.get('size_bytes')}")
            print(f"artifact_schema_version={artifact.get('schema_version')}")
            print(f"artifact_created_utc={artifact.get('created_utc')}")
        for check in payload.get("checks", []):
            detail = str(check.get("detail")).replace("\n", "\\n")
            print(f"{check.get('status')} {check.get('name')} {detail}")
        for blocker in payload.get("blockers", []):
            print(f"blocker={blocker}")
        for action in payload.get("next_actions", []):
            print(f"next_action={action}")
    elif status in {"OPERATOR_WORKFLOW_CERT_OK", "OPERATOR_WORKFLOW_CERT_FAILED"}:
        for line in format_operator_workflow_certification_text(payload):
            print(line)
    elif status in {"RELEASE_RECEIPTS_OK", "RELEASE_RECEIPT_OK"}:
        if payload.get("receipt_id"):
            print(f"receipt_id={payload.get('receipt_id')}")
        if payload.get("head_sha"):
            print(f"head_sha={payload.get('head_sha')}")
        if payload.get("current_head"):
            print(f"current_head={payload.get('current_head')}")
        if "count" in payload:
            print(f"count={payload.get('count')}")
        summary_counts = payload.get("summary")
        if isinstance(summary_counts, dict) and "total" in summary_counts:
            print(f"valid={summary_counts.get('valid')}")
            print(f"invalid={summary_counts.get('invalid')}")
            print(f"by_type={json.dumps(summary_counts.get('by_type', {}), sort_keys=True)}")
            print(f"by_status={json.dumps(summary_counts.get('by_status', {}), sort_keys=True)}")
        rows = payload.get("receipts", [])
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict):
                    print(
                        f"{'VALID' if row.get('valid') else 'INVALID'} {row.get('receipt_id')} "
                        f"{row.get('receipt_type')} {row.get('status')} {row.get('head_sha')} {row.get('file_sha256')}"
                    )
        summary = payload.get("summary")
        if status == "RELEASE_RECEIPT_OK" and isinstance(summary, dict):
            print(
                f"{'VALID' if summary.get('valid') else 'INVALID'} {summary.get('receipt_id')} "
                f"{summary.get('receipt_type')} {summary.get('status')} {summary.get('head_sha')} {summary.get('file_sha256')}"
            )
            if summary.get("validation_error"):
                print(f"validation_error={summary.get('validation_error')}")
        receipt = payload.get("receipt")
        if isinstance(receipt, dict):
            print(f"created_utc={receipt.get('created_utc')}")
            print(f"command={' '.join(str(part) for part in receipt.get('command', []))}")
    elif status in {"DOCTOR_OK", "DOCTOR_WARN", "DOCTOR_FAIL"}:
        summary = payload.get("summary", {})
        if isinstance(summary, dict):
            print(f"version={payload.get('version')}")
            print(f"sources={summary.get('source_count', 0)}")
            print(f"index_status={summary.get('index_status')}")
            print(f"semantic_store_status={summary.get('semantic_store_status')}")
            print(f"grants={summary.get('directory_grant_count', 0)}")
            print(f"conversations={summary.get('conversation_count', 0)}")
            print(f"runs={summary.get('run_count', 0)}")
            print(f"memories={summary.get('memory_count', 0)}")
            print(f"enabled_memories={summary.get('enabled_memory_count', 0)}")
            print(f"model_provider={summary.get('model_provider')}")
        for check in payload.get("checks", []):
            print(f"{check.get('status')} {check.get('name')} {check.get('detail')}")
        for recommendation in payload.get("recommendations", []):
            print(f"recommendation={recommendation}")
    elif status in {"MODEL_PROVIDERS_OK", "MODEL_PROVIDER_STATUS"}:
        providers = payload.get("providers")
        if isinstance(providers, list):
            print(f"providers={len(providers)}")
            for provider in providers:
                if isinstance(provider, dict):
                    warnings = ",".join(str(warning) for warning in provider.get("warnings", []))
                    print(
                        f"{provider.get('status')} {provider.get('name')} "
                        f"default_model={provider.get('default_model')} live={provider.get('live')} "
                        f"warnings={warnings or 'none'}"
                    )
        provider = payload.get("provider")
        if isinstance(provider, dict):
            warnings = ",".join(str(warning) for warning in provider.get("warnings", []))
            print(f"provider={provider.get('name')}")
            print(f"status={provider.get('status')}")
            print(f"default_model={provider.get('default_model')}")
            print(f"live={provider.get('live')}")
            print(f"requires_live_mode={provider.get('requires_live_mode')}")
            print(f"live_mode_enabled={provider.get('live_mode_enabled')}")
            print(f"api_key_env={provider.get('api_key_env')}")
            print(f"api_key_configured={provider.get('api_key_configured')}")
            print(f"optional_dependency={provider.get('optional_dependency')}")
            print(f"dependency_available={provider.get('dependency_available')}")
            print(f"warnings={warnings or 'none'}")
    elif status in {"PRODUCT_AUDIT_OK", "PRODUCT_AUDIT_OPEN", "PRODUCT_AUDIT_BLOCKED"}:
        counts = payload.get("counts", {})
        print(f"readiness_percent={payload.get('readiness_percent')}")
        if isinstance(counts, dict):
            print(f"pass={counts.get('pass', 0)}")
            print(f"open={counts.get('open', 0)}")
            print(f"blocked={counts.get('blocked', 0)}")
            print(f"total={counts.get('total', 0)}")
        print(f"next_recommended_vector={payload.get('next_recommended_vector')}")
        for requirement in payload.get("requirements", []):
            print(f"{requirement.get('status')} {requirement.get('requirement_id')} {requirement.get('gap')}")
    elif status in {"PRODUCT_ROADMAP_OK", "PRODUCT_ROADMAP_OPEN", "PRODUCT_ROADMAP_BLOCKED"}:
        audit_counts = payload.get("audit_counts", {})
        print(f"readiness_percent={payload.get('readiness_percent')}")
        if isinstance(audit_counts, dict):
            print(f"audit_pass={audit_counts.get('pass', 0)}")
            print(f"audit_open={audit_counts.get('open', 0)}")
            print(f"audit_blocked={audit_counts.get('blocked', 0)}")
            print(f"audit_total={audit_counts.get('total', 0)}")
        print(f"next_recommended_stage={payload.get('next_recommended_stage')}")
        print(f"next_recommended_vector={payload.get('next_recommended_vector')}")
        for stage in payload.get("stages", []):
            counts = stage.get("counts", {})
            if not isinstance(counts, dict):
                counts = {}
            open_requirements = ",".join(str(item) for item in stage.get("open_requirements", []))
            print(
                f"{stage.get('status')} {stage.get('stage_id')} "
                f"pass={counts.get('pass', 0)} open={counts.get('open', 0)} "
                f"blocked={counts.get('blocked', 0)} total={counts.get('total', 0)}"
            )
            if open_requirements:
                print(f"open_requirements={open_requirements}")
            if stage.get("gap"):
                print(f"gap={stage.get('gap')}")
            print(f"next_step={stage.get('next_step')}")
    elif status in {
        "GIS_INSPECT_OK",
        "GIS_INSPECT_WARN",
        "GIS_SPATIAL_JOIN_OK",
        "GIS_GEOMETRY_COMPARE_OK",
        "GIS_GEOMETRY_COMPARE_WARN",
        "GIS_OVERLAY_OK",
        "GIS_OVERLAY_WARN",
        "GIS_REPROJECT_OK",
        "GIS_REPROJECT_WARN",
        "GIS_CSV_POINTS_OK",
        "GIS_CSV_POINTS_WARN",
        "GIS_BBOX_FILTER_OK",
        "GIS_BBOX_FILTER_WARN",
        "GIS_CLIP_BBOX_OK",
        "GIS_CLIP_BBOX_WARN",
        "GIS_MEASURE_OK",
        "GIS_MEASURE_WARN",
        "GIS_CRS_REPROJECT_OK",
        "GIS_CRS_REPROJECT_WARN",
        "GIS_TOPOLOGY_REPAIR_OK",
        "GIS_TOPOLOGY_REPAIR_WARN",
        "GIS_ELLIPSOIDAL_OK",
        "GIS_ELLIPSOIDAL_WARN",
        "GIS_VECTOR_FORMAT_OK",
        "GIS_RASTER_INSPECT_OK",
        "GIS_RASTER_SAMPLE_OK",
        "GIS_RASTER_CLIP_OK",
        "GIS_RASTER_RESAMPLE_OK",
        "GIS_RASTER_TERRAIN_OK",
        "GIS_RASTER_HILLSHADE_OK",
        "GIS_RASTER_DEPRESSION_FILL_OK",
        "GIS_RASTER_D8_OK",
        "GIS_RASTER_D8_WARN",
        "GIS_VECTOR_RASTER_OK",
        "GIS_VECTOR_RASTER_WARN",
        "GIS_ZONAL_STATS_OK",
        "GIS_ZONAL_STATS_WARN",
        "GIS_CORPUS_VALIDATION_OK",
        "GIS_MAP_EXPORT_MANIFEST_OK",
        "GIS_RENDER_VALIDATION_OK",
        "GIS_RENDER_VALIDATION_WARN",
    }:
        print(status)
        print(f"operation={payload.get('operation')}")
        print(f"report_id={payload.get('report_id')}")
        print(f"report_path={payload.get('report_path')}")
        print(f"report_sha256={payload.get('report_sha256')}")
        source = payload.get("source")
        if isinstance(source, dict):
            if "feature_count" in source:
                print(f"feature_count={source.get('feature_count')}")
            if "row_count" in source:
                print(f"source_row_count={source.get('row_count')}")
            if "sha256" in source:
                print(f"source_sha256={source.get('sha256')}")
            if "header_count" in source:
                print(f"header_count={source.get('header_count')}")
            if "crs" in source:
                print(f"crs={source.get('crs')}")
            if "crs_status" in source:
                print(f"crs_status={source.get('crs_status')}")
            if "format" in source:
                print(f"source_format={source.get('format')}")
            if "bytes" in source:
                print(f"source_bytes={source.get('bytes')}")
            if "width" in source:
                print(f"source_width={source.get('width')}")
            if "height" in source:
                print(f"source_height={source.get('height')}")
            if "mode" in source:
                print(f"source_mode={source.get('mode')}")
        for source_name in ("vector_source", "raster_source"):
            named_source = payload.get(source_name)
            if isinstance(named_source, dict):
                print(f"{source_name}_sha256={named_source.get('sha256')}")
                if "crs" in named_source:
                    print(f"{source_name}_crs={named_source.get('crs')}")
                if "feature_count" in named_source:
                    print(f"{source_name}_feature_count={named_source.get('feature_count')}")
        assets = payload.get("assets")
        if isinstance(assets, list):
            print(f"asset_count={len(assets)}")
            for asset in assets:
                if isinstance(asset, dict):
                    print(
                        f"asset={asset.get('asset_id')} sha256={asset.get('sha256')} "
                        f"type={asset.get('asset_type')} "
                        f"features={asset.get('feature_count')} grid={asset.get('width')}x{asset.get('height')} "
                        f"crs={asset.get('declared_crs')}"
                    )
        if payload.get("join_cardinality"):
            print(f"join_cardinality={payload.get('join_cardinality')}")
        if payload.get("match_on"):
            print(f"match_on={payload.get('match_on')}")
        parameters = payload.get("parameters")
        if isinstance(parameters, dict):
            for key in (
                "measurement_mode",
                "adapter",
                "topology_adapter",
                "planar_overlay_adapter",
                "overlay_adapter",
                "coordinate_units",
                "area_units",
                "length_units",
                "mode",
                "bbox",
                "overlay_operation",
                "source_crs",
                "target_crs",
                "always_xy",
                "axis_order_policy",
                "transformer_definition_sha256",
                "accuracy",
                "ellipsoid",
                "band",
                "cell_inclusion_rule",
                "coverage_measurement",
                "coverage_area_units",
                "weighted_statistics",
                "implicit_reprojection",
                "requested_bbox",
                "effective_bbox",
                "width",
                "height",
                "method",
                "elevation_units",
                "horizontal_units",
                "horizontal_unit_factor",
                "x_resolution",
                "y_resolution",
                "cell_area_square_metres",
                "maximum_fill_depth_m",
                "connectivity",
                "slope_units",
                "aspect_units",
                "flat_aspect_policy",
                "neighborhood_policy",
                "azimuth_degrees_clockwise_from_north",
                "altitude_degrees_above_horizon",
                "illumination_model",
                "output_scale",
                "nodata_policy",
                "elevation_tolerance_m",
                "gradient_tie_tolerance",
                "direction_convention",
                "boundary_policy",
                "fill_policy",
                "breach_policy",
                "sink_policy",
                "flat_policy",
                "tie_policy",
                "accumulation_policy",
            ):
                if key in parameters:
                    print(f"{key}={parameters.get(key)}")
        output = payload.get("output")
        if isinstance(output, dict):
            print(f"output_path={output.get('path')}")
            print(f"output_sha256={output.get('sha256')}")
            print(f"output_crs={output.get('crs')}")
            if "width" in output:
                print(f"output_width={output.get('width')}")
            if "height" in output:
                print(f"output_height={output.get('height')}")
        invariants = payload.get("invariants")
        if isinstance(invariants, dict):
            for key in (
                "crs_match",
                "crs_mismatch_allowed",
                "point_row_conservation",
                "source_crs",
                "target_crs",
                "crs_changed",
                "feature_row_conservation",
                "coordinate_count_conservation",
                "transformed_feature_count",
                "feature_key_conservation",
                "compared_count",
                "exact_equal_count",
                "topological_equal_count",
                "topology_unresolved_count",
                "topology_valid_count",
                "topology_invalid_count",
                "topology_planar_xy_only_count",
                "topology_not_applicable_count",
                "geometry_difference_count",
                "coordinate_dimension_mismatch_count",
                "vertex_symmetric_difference_total",
                "max_hausdorff_vertex_distance",
                "planar_overlay_measured_count",
                "planar_overlay_not_applicable_count",
                "planar_overlay_unresolved_count",
                "planar_overlay_difference_count",
                "planar_overlay_intersection_area_total",
                "planar_overlay_symmetric_difference_area_total",
                "max_planar_symmetric_difference_area",
                "required_columns_present",
                "source_row_count",
                "output_feature_count",
                "input_feature_count",
                "retained_feature_count",
                "clipped_feature_count",
                "unchanged_feature_count",
                "excluded_feature_count",
                "excluded_outside_count",
                "excluded_null_empty_count",
                "excluded_unresolved_count",
                "source_coordinate_count",
                "output_coordinate_count",
                "output_crs",
                "skipped_row_count",
                "row_accounting_closed",
                "left_feature_count",
                "right_feature_count",
                "shared_feature_key_count",
                "left_only_count",
                "right_only_count",
                "emitted_feature_count",
                "empty_input_count",
                "empty_result_count",
                "unresolved_pair_count",
                "unsupported_pair_count",
                "non_polygon_result_count",
                "feature_key_accounting_closed",
                "overlay_pair_accounting_closed",
                "result_area_total",
                "result_length_total",
                "coordinate_dimension",
                "feature_count",
                "measured_feature_count",
                "null_empty_count",
                "invalid_count",
                "unsupported_count",
                "total_coordinate_count",
                "total_part_count",
                "total_ring_count",
                "total_hole_count",
                "total_area",
                "total_length",
                "source_crs_parseable",
                "target_crs_parseable",
                "axis_order_explicit",
                "transform_pipeline_frozen",
                "output_accounting_closed",
                "repair_is_explicit",
                "total_area_m2",
                "total_length_m",
                "source_hash_present",
                "format_supported",
                "band_accounting_closed",
                "dimensions_positive",
                "point_accounting_closed",
                "source_and_output_hash_present",
                "feature_accounting_closed",
                "cell_accounting_closed",
                "coverage_accounting_closed",
                "crs_exactly_matched",
                "nodata_separate_from_zero",
                "no_implicit_reprojection",
                "dimensions_exact",
                "bounds_preserved",
                "band_count_preserved",
                "nodata_definition_preserved",
                "nodata_accounting_recorded",
                "transactional_output_published",
                "asset_accounting_closed",
                "all_asset_hashes_matched",
                "all_feature_counts_matched",
                "all_stable_ids_present_and_unique",
                "all_geometries_valid",
                "all_coordinate_dimensions_accounted",
                "asset_type_accounting_closed",
                "all_raster_grids_matched",
                "all_raster_band_values_accounted",
                "projected_crs_required",
                "horizontal_units_metre",
                "vertical_units_metre",
                "axis_aligned_transform",
                "dimensions_preserved",
                "transform_preserved",
                "output_band_count_exact",
                "source_cell_accounting_closed",
                "seed_accounting_closed",
                "processed_accounting_closed",
                "change_accounting_closed",
                "nodata_preserved",
                "outlet_seeds_unchanged",
                "elevations_never_lowered",
                "fill_depth_matches_elevation_delta",
                "fill_depth_nonnegative",
                "maximum_fill_depth_within_limit",
                "fill_volume_accounting_closed",
                "slope_cell_accounting_closed",
                "aspect_cell_accounting_closed",
                "neighborhood_accounting_closed",
                "flat_aspect_accounting_closed",
                "terrain_lineage_hashes_present",
                "terrain_source_identity_bound",
                "output_semantics_exact",
                "cell_accounting_closed",
                "illumination_accounting_closed",
                "hillshade_range_bounded",
                "terrain_validity_mask_preserved",
                "state_accounting_closed",
                "flow_edge_accounting_closed",
                "terminal_state_accounting_closed",
                "direction_state_accounting_closed",
                "terminal_contribution_accounting_closed",
                "terminal_area_accounting_closed",
                "strict_descent_edges",
                "accumulation_range_bounded",
                "contributing_area_matches_cell_area",
                "provenance_complete",
                "layer_count",
                "all_layer_hashes_present",
                "output_hash_present",
                "renderer_identity_present",
                "decode_success",
                "dimensions_positive",
                "dimensions_meet_minimum",
                "alpha_accounting_closed",
                "visible_pixel_count",
                "transparent_pixel_count",
                "unique_color_count",
                "non_dominant_pixel_count",
                "nonblank_content_present",
                "manifest_binding_closed",
            ):
                if key in invariants:
                    print(f"{key}={invariants.get(key)}")
        skipped_rows = payload.get("skipped_rows")
        if isinstance(skipped_rows, list) and skipped_rows:
            for row in skipped_rows:
                if isinstance(row, dict):
                    print(f"skipped_row={row.get('row_number')} status={row.get('status')}")
        state_counts = payload.get("state_counts")
        if isinstance(state_counts, dict):
            for state, count in state_counts.items():
                print(f"{state}={count}")
        terrain_accounting = payload.get("terrain_accounting")
        if isinstance(terrain_accounting, dict):
            for key, value in terrain_accounting.items():
                print(f"{key}={value}")
        hillshade_accounting = payload.get("hillshade_accounting")
        if isinstance(hillshade_accounting, dict):
            for key, value in hillshade_accounting.items():
                print(f"{key}={value}")
        depression_fill_accounting = payload.get("depression_fill_accounting")
        if isinstance(depression_fill_accounting, dict):
            for key, value in depression_fill_accounting.items():
                print(f"{key}={value}")
        flow_accounting = payload.get("flow_accounting")
        if isinstance(flow_accounting, dict):
            for key, value in flow_accounting.items():
                print(f"{key}={value}")
        manifest = payload.get("manifest")
        if isinstance(manifest, dict):
            for key in ("driver", "width", "height", "band_count", "crs", "feature_count", "feature_table_count", "shape_type_code"):
                if key in manifest:
                    print(f"manifest_{key}={manifest.get(key)}")
        renderer = payload.get("renderer")
        if isinstance(renderer, dict):
            print(f"renderer={renderer.get('name')}")
            print(f"renderer_version={renderer.get('version')}")
        layers = payload.get("layers")
        if isinstance(layers, list):
            print(f"bound_layer_count={len(layers)}")
        warnings = payload.get("warnings")
        if warnings:
            print("warnings=" + ",".join(str(warning) for warning in warnings))
    elif status in {"OCR_PDF_OK", "OCR_PDF_WARN"}:
        print(status)
        print(f"operation={payload.get('operation')}")
        print(f"report_id={payload.get('report_id')}")
        print(f"report_path={payload.get('report_path')}")
        print(f"report_sha256={payload.get('report_sha256')}")
        source = payload.get("source")
        if isinstance(source, dict):
            print(f"source_sha256={source.get('sha256')}")
            print(f"source_page_count={source.get('page_count')}")
        renderer = payload.get("renderer")
        if isinstance(renderer, dict):
            print(f"pdf_renderer={renderer.get('name')}")
            print(f"pdf_renderer_version={renderer.get('version')}")
            print(f"dpi={renderer.get('dpi')}")
        invariants = payload.get("invariants")
        if isinstance(invariants, dict):
            for key in ("rendered_page_count", "ocr_page_count", "total_span_count", "no_text_page_count"):
                print(f"{key}={invariants.get(key)}")
        warnings = payload.get("warnings")
        if warnings:
            print("warnings=" + ",".join(str(warning) for warning in warnings))
    elif status in {"OCR_ANALYSIS_OK", "OCR_ANALYSIS_NO_TEXT"}:
        print(status)
        print(f"operation={payload.get('operation')}")
        print(f"report_id={payload.get('report_id')}")
        print(f"report_path={payload.get('report_path')}")
        print(f"report_sha256={payload.get('report_sha256')}")
        source = payload.get("source")
        if isinstance(source, dict):
            print(f"source_sha256={source.get('sha256')}")
            print(f"mime_type={source.get('mime_type')}")
            print(f"dimensions={source.get('width')}x{source.get('height')}")
        engine = payload.get("engine")
        if isinstance(engine, dict):
            print(f"ocr_engine={engine.get('name')}")
            print(f"ocr_engine_version={engine.get('version')}")
            print(f"language={engine.get('language')}")
            print(f"layout_mode={engine.get('layout_mode')}")
        invariants = payload.get("invariants")
        if isinstance(invariants, dict):
            for key in ("span_count", "low_confidence_count", "empty_text_state"):
                print(f"{key}={invariants.get(key)}")
        warnings = payload.get("warnings")
        if warnings:
            print("warnings=" + ",".join(str(warning) for warning in warnings))
    elif "answer" in payload and "conversation" in payload:
        answer = payload.get("answer", {})
        conversation = payload.get("conversation", {})
        print(f"conversation_id={conversation.get('conversation_id')}")
        if isinstance(answer, dict):
            print(f"answer_status={answer.get('citation_status') or answer.get('status')}")
            if answer.get("run_id"):
                print(f"run_id={answer.get('run_id')}")
            for citation in answer.get("cited_chunks", []):
                if isinstance(citation, dict):
                    print(
                        "citation="
                        f"{citation.get('citation_order')} "
                        f"chunk_id={citation.get('chunk_id')} "
                        f"source_id={citation.get('source_id')} "
                        f"rank={citation.get('retrieval_rank')}"
                    )
            if answer.get("answer"):
                print(answer.get("answer"))
    elif "run_id" in payload:
        print(f"run_id={payload.get('run_id')}")
        print(f"citation_status={payload.get('citation_status')}")
        print(f"retrieval_strategy={payload.get('retrieval_strategy')}")
        for citation in payload.get("cited_chunks", []):
            if isinstance(citation, dict):
                print(
                    "citation="
                    f"{citation.get('citation_order')} "
                    f"chunk_id={citation.get('chunk_id')} "
                    f"source_id={citation.get('source_id')} "
                    f"rank={citation.get('retrieval_rank')}"
                )
        if payload.get("answer"):
            print(payload.get("answer"))
    elif "answer" in payload:
        print(payload["answer"])
    elif "files_ingested" in payload:
        print(f"files_ingested={payload['files_ingested']}")
        if "entries_seen" in payload:
            print(
                f"entries_seen={payload['entries_seen']} skipped={len(payload.get('skipped', []))} "
                f"failed={len(payload.get('failed', []))}"
            )
        for row in payload.get("skipped", []):
            print(f"SKIPPED {row.get('name')} {row.get('reason')}")
        for row in payload.get("failed", []):
            print(f"FAILED {row.get('name')} {row.get('status')}")
    elif "source" in payload:
        source = payload["source"]
        print(f"source_id={source.get('source_id')} chunks_added={payload.get('chunks_added', 0)}")
    elif "conversations" in payload:
        print(f"conversations={len(payload.get('conversations', []))}")
        for conversation in payload.get("conversations", []):
            print(
                f"{conversation.get('conversation_id')} {conversation.get('title')} "
                f"turns={conversation.get('turn_count', 0)} status={conversation.get('last_status')}"
            )
    elif "conversation_id" in payload and "turns" in payload:
        print(f"conversation_id={payload.get('conversation_id')}")
        print(f"title={payload.get('title')}")
        print(f"turns={len(payload.get('turns', []))}")
        for turn in payload.get("turns", []):
            print(f"{turn.get('role')} {turn.get('status')} {turn.get('run_id') or ''}".rstrip())
    elif "runs" in payload:
        print(f"runs={len(payload.get('runs', []))}")
        for run in payload.get("runs", []):
            print(f"{run.get('run_id')} {run.get('citation_status') or run.get('status')} {run.get('retrieval_strategy')}")
    elif "tools" in payload:
        print(f"tools={len(payload.get('tools', []))}")
        for tool in payload.get("tools", []):
            print(
                f"{tool.get('name')} approval={tool.get('requires_approval')} mutates={tool.get('mutates_state')}"
            )
    elif "tool_calls" in payload:
        print(f"tool_calls={len(payload.get('tool_calls', []))}")
        for call in payload.get("tool_calls", []):
            print(f"{call.get('tool_call_id')} {call.get('status')} {call.get('tool_name')}")
    elif "tool_call" in payload:
        call = payload.get("tool_call", {})
        if isinstance(call, dict):
            print(f"tool_call_id={call.get('tool_call_id')}")
            print(f"tool_name={call.get('tool_name')}")
            print(f"tool_status={call.get('status')}")
        result = payload.get("result")
        if isinstance(result, dict):
            print(f"result_status={result.get('status')}")
    elif "events" in payload:
        print(f"events={len(payload.get('events', []))}")
        for event in payload.get("events", []):
            print(f"{event.get('event_id')} {event.get('event')} {event.get('status')}")
    elif "memories" in payload:
        print(f"memories={len(payload.get('memories', []))}")
        print(f"enabled={payload.get('enabled_count', 0)}")
        for item in payload.get("memories", []):
            state = "enabled" if item.get("enabled") else "disabled"
            print(f"{item.get('memory_id')} {state} {item.get('kind')} {item.get('content')}")
    elif "memory" in payload:
        item = payload.get("memory", {})
        if isinstance(item, dict):
            state = "enabled" if item.get("enabled") else "disabled"
            print(f"memory_id={item.get('memory_id')}")
            print(f"memory_status={state}")
            print(f"kind={item.get('kind')}")
    elif payload.get("status") in {"MEMORY_DELETE_OK", "ERROR_MEMORY_NOT_FOUND"}:
        print(f"memory_id={payload.get('memory_id')}")
        print(f"removed={payload.get('removed', 0)}")
    elif payload.get("status") in {"SECURITY_OK", "SECURITY_WARN", "SECURITY_FAIL"}:
        print(f"deployment_profile={payload.get('deployment_profile')}")
        print(f"production_ready={payload.get('production_ready')}")
        for check in payload.get("checks", []):
            print(f"{check.get('status')} {check.get('name')} {check.get('detail')}")
        for recommendation in payload.get("recommendations", []):
            print(f"recommendation={recommendation}")
    elif payload.get("status") == "RUN_HISTORY_OK":
        print(f"run_count={payload.get('run_count', 0)}")
        print(f"citation_ok={payload.get('citation_ok', 0)}")
        print(f"latest_run_id={payload.get('latest_run_id')}")
    elif "sources" in payload:
        print(f"sources={len(payload.get('sources', []))}")
        index = payload.get("index", {})
        if isinstance(index, dict):
            print(f"index_status={index.get('status')}")
            print(f"indexed_chunk_count={index.get('indexed_chunk_count', 0)}")
            semantic_store = index.get("semantic_store", {})
            if isinstance(semantic_store, dict):
                print(f"semantic_store_status={semantic_store.get('status')}")
                print(f"semantic_store_indexed_chunk_count={semantic_store.get('indexed_chunk_count', 0)}")
        for source in payload.get("sources", []):
            print(f"{source.get('source_id')} {source.get('file_name')} chunks={source.get('chunk_count', 0)}")
    elif "removed_chunks" in payload:
        print(f"source_id={payload.get('source_id')}")
        print(f"removed_chunks={payload.get('removed_chunks', 0)}")
        print(f"remaining_sources={payload.get('remaining_sources', 0)}")
    elif "index_status" in payload:
        print(f"index_status={payload.get('index_status')}")
        print(f"indexed_chunk_count={payload.get('indexed_chunk_count', 0)}")
        if payload.get("semantic_store_status"):
            print(f"semantic_store_status={payload.get('semantic_store_status')}")
            print(f"semantic_store_indexed_chunk_count={payload.get('semantic_store_indexed_chunk_count', 0)}")
    elif payload.get("status") in {"INDEX_OK", "INDEX_STALE", "INDEX_MISSING"}:
        print(f"chunk_count={payload.get('chunk_count', 0)}")
        print(f"indexed_chunk_count={payload.get('indexed_chunk_count', 0)}")
        print(f"stale={payload.get('stale')}")
        semantic_store = payload.get("semantic_store", {})
        if isinstance(semantic_store, dict):
            print(f"semantic_store_status={semantic_store.get('status')}")
            print(f"semantic_store_stale={semantic_store.get('stale')}")
    elif "readiness_percent" in payload:
        print(f"active_vector={payload.get('active_vector')}")
        print(f"recommended_mode={payload.get('recommended_mode')}")
        print(f"readiness_percent={payload.get('readiness_percent')}")
    elif "checked" in payload:
        print(f"checked={len(payload.get('checked', []))}")
    elif "grants" in payload:
        print(f"grants={len(payload.get('grants', []))}")
        for grant in payload.get("grants", []):
            print(grant.get("canonical_root"))
    elif "canonical_root" in payload:
        print(f"canonical_root={payload.get('canonical_root')}")
    elif payload.get("status") in {"CONVERSATION_DELETE_OK", "ERROR_CONVERSATION_NOT_FOUND"}:
        print(f"conversation_id={payload.get('conversation_id')}")
        print(f"removed={payload.get('removed')}")
    elif "path" in payload:
        print(f"path={payload.get('path')}")


def emit_error(status: str, detail: str, output_format: str = "json") -> None:
    payload = {"status": status, "detail": detail}
    if output_format == "json":
        print(json.dumps(payload, indent=2, ensure_ascii=False), file=sys.stderr)
        return
    print(f"{status} {detail}", file=sys.stderr)


def run_ask(args: argparse.Namespace, cfg: Settings) -> int:
    result = answer_question(
        " ".join(args.query),
        top_k=args.top_k,
        retrieval_strategy=args.strategy,
        model_provider=args.provider,
        model_name=args.model,
        allow_mock_fallback=args.allow_mock_fallback,
        allow_live=args.allow_live,
        require_offline=args.require_offline,
        cfg=cfg,
        persist=not args.no_persist,
    )
    emit_payload(result, args.format)
    if result.get("status", "").startswith("ERROR_"):
        return 2
    return 0 if result.get("citation_status") == "CITATION_OK" else 3


def run_ingest(args: argparse.Namespace, cfg: Settings) -> int:
    path = Path(args.path)
    if not path.is_absolute():
        path = cfg.project_root / path
    if not path.exists():
        raise MucaroCLIError("ERROR_INPUT_PATH_NOT_FOUND", str(path))
    if not path.is_file() and not path.is_dir():
        raise MucaroCLIError("ERROR_INPUT_PATH_UNSUPPORTED", str(path))
    permission = check_directory_permission(path, cfg)
    if permission["status"] != "PERMISSION_OK":
        if not args.grant_directory_access:
            raise MucaroCLIError(str(permission["status"]), str(permission["detail"]))
        grant = prompt_for_directory_grant(Path(str(permission["canonical_root"])), cfg)
        permission = {"status": "PERMISSION_OK", "scope": "granted_directory", "grant": grant}
    result = ingest_folder(path, cfg) if path.is_dir() else ingest_file(path, cfg)
    result["directory_permission"] = permission
    emit_payload(result, args.format)
    return 0


def _doctor_check(name: str, status: str, detail: str) -> dict[str, str]:
    return {"name": name, "status": status, "detail": detail}


def _safe_payload_count(table: str, cfg: Settings) -> int:
    if not cfg.sqlite_path.exists():
        return 0
    return len(list_payloads(table, cfg.sqlite_path))


def build_doctor_report(cfg: Settings) -> dict[str, Any]:
    checks: list[dict[str, str]] = []
    recommendations: list[str] = []

    checks.append(
        _doctor_check(
            "project_root",
            "PASS" if cfg.project_root.exists() else "FAIL",
            str(cfg.project_root),
        )
    )
    missing_dirs = [
        str(path)
        for path in [cfg.data_dir, cfg.input_dir, cfg.processed_dir, cfg.export_dir, cfg.index_dir]
        if not path.exists()
    ]
    checks.append(
        _doctor_check(
            "data_directories",
            "PASS" if not missing_dirs else "WARN",
            "all present" if not missing_dirs else f"missing={len(missing_dirs)}",
        )
    )
    if missing_dirs:
        recommendations.append("Run `mucaro ingest data/input` or start the app once to initialize local data directories.")

    sources = get_sources(cfg)
    chunks = []
    try:
        from .ingestion import get_chunks

        chunks = get_chunks(cfg)
    except Exception:
        chunks = []
    checks.append(
        _doctor_check(
            "source_library",
            "PASS" if sources and chunks else "WARN",
            f"sources={len(sources)} chunks={len(chunks)}",
        )
    )
    if not sources or not chunks:
        recommendations.append("Ingest approved local files before asking source-grounded questions.")

    index = get_index_status(cfg)
    semantic_store = index.get("semantic_store", {})
    checks.append(
        _doctor_check(
            "persistent_index",
            "PASS" if index.get("status") == "INDEX_OK" else "WARN",
            str(index.get("status")),
        )
    )
    if index.get("status") != "INDEX_OK":
        recommendations.append("Run `mucaro sources reindex` after ingesting sources to repair the persistent index.")
    checks.append(
        _doctor_check(
            "semantic_store",
            "PASS" if isinstance(semantic_store, dict) and semantic_store.get("status") == "SEMANTIC_STORE_OK" else "WARN",
            str(semantic_store.get("status") if isinstance(semantic_store, dict) else "SEMANTIC_STORE_UNKNOWN"),
        )
    )
    if not isinstance(semantic_store, dict) or semantic_store.get("status") != "SEMANTIC_STORE_OK":
        recommendations.append("Run `mucaro sources reindex` after ingesting sources to repair the semantic store.")

    try:
        grants = load_directory_grants(cfg)
        checks.append(_doctor_check("directory_permissions", "PASS", f"grants={len(grants)}"))
    except DirectoryPermissionError as exc:
        grants = []
        checks.append(_doctor_check("directory_permissions", "FAIL", exc.status))
        recommendations.append("Repair or remove the directory permission ledger under data/processed.")

    live_mode = os.getenv("MUCARO_AI_LIVE_MODE") == "1"
    try:
        configured_model_provider = model_provider_status(cfg.default_model_provider)
    except ModelProviderError as exc:
        configured_model_provider = {
            "name": cfg.default_model_provider,
            "status": exc.status,
            "live_mode_enabled": live_mode,
            "api_key_configured": None,
            "dependency_available": None,
            "warnings": [exc.detail],
        }
    provider_status = str(configured_model_provider.get("status"))
    if provider_status == "MODEL_PROVIDER_READY":
        model_status = "PASS"
    elif provider_status in {"MODEL_PROVIDER_DISABLED", "MODEL_PROVIDER_NOT_READY"}:
        model_status = "WARN"
    else:
        model_status = "FAIL"
    model_detail = (
        f"{provider_status} provider={configured_model_provider.get('name')} "
        f"live_mode={configured_model_provider.get('live_mode_enabled')} "
        f"api_key_configured={configured_model_provider.get('api_key_configured')} "
        f"dependency_available={configured_model_provider.get('dependency_available')}"
    )
    if provider_status in {"MODEL_PROVIDER_DISABLED", "MODEL_PROVIDER_NOT_READY"}:
        if configured_model_provider.get("name") == "anthropic":
            recommendations.append(
                "For live Anthropic mode, install `.[anthropic]`, set MUCARO_AI_LIVE_MODE=1, and set ANTHROPIC_API_KEY."
            )
        else:
            recommendations.append("Inspect `mucaro models list` and select a ready provider.")
    elif model_status == "FAIL":
        recommendations.append("Set MUCARO_AI_MODEL_PROVIDER to a supported provider from `mucaro models list`.")
    checks.append(_doctor_check("model_provider", model_status, model_detail))

    checks.append(
        _doctor_check(
            "operator_auth",
            "PASS" if cfg.operator_token else "WARN",
            "enabled" if cfg.operator_token else "disabled",
        )
    )
    if not cfg.operator_token:
        recommendations.append("Set MUCARO_AI_OPERATOR_TOKEN when exposing the local API beyond a private machine.")
    security = build_security_report(cfg)
    security_check_status = "FAIL" if security["status"] == "SECURITY_FAIL" else "WARN" if security["status"] == "SECURITY_WARN" else "PASS"
    checks.append(_doctor_check("security_profile", security_check_status, security["status"]))
    recommendations.extend(security.get("recommendations", []))

    conversation_count = _safe_payload_count("conversations", cfg)
    run_count = _safe_payload_count("runs", cfg)
    memory_payload = list_memory_items(cfg)
    checks.append(_doctor_check("assistant_history", "PASS", f"conversations={conversation_count} runs={run_count}"))
    checks.append(
        _doctor_check(
            "assistant_memory",
            "PASS",
            f"memories={memory_payload.get('memory_count', 0)} enabled={memory_payload.get('enabled_count', 0)}",
        )
    )
    tools = list_tools().get("tools", [])
    checks.append(_doctor_check("tool_runtime", "PASS" if tools else "WARN", f"allowed_tools={len(tools)}"))

    failed = [check for check in checks if check["status"] == "FAIL"]
    warned = [check for check in checks if check["status"] == "WARN"]
    status = "DOCTOR_FAIL" if failed else "DOCTOR_WARN" if warned else "DOCTOR_OK"
    return {
        "status": status,
        "version": package_version(),
        "project_root": str(cfg.project_root),
        "summary": {
            "source_count": len(sources),
            "chunk_count": len(chunks),
            "index_status": index.get("status"),
            "semantic_store_status": semantic_store.get("status") if isinstance(semantic_store, dict) else "SEMANTIC_STORE_UNKNOWN",
            "directory_grant_count": len(grants),
            "conversation_count": conversation_count,
            "run_count": run_count,
            "memory_count": memory_payload.get("memory_count", 0),
            "enabled_memory_count": memory_payload.get("enabled_count", 0),
            "tool_count": len(tools),
            "model_provider": cfg.default_model_provider,
            "live_mode": live_mode,
            "model_provider_status": provider_status,
            "auth_required": bool(cfg.operator_token),
            "deployment_profile": cfg.deployment_profile,
            "security_status": security.get("status"),
        },
        "checks": checks,
        "recommendations": sorted(set(recommendations)),
    }


def run_models_list(args: argparse.Namespace, cfg: Settings) -> int:
    del cfg
    emit_payload({"status": "MODEL_PROVIDERS_OK", "providers": list_model_providers()}, args.format)
    return 0


def run_models_status(args: argparse.Namespace, cfg: Settings) -> int:
    provider = args.provider or cfg.default_model_provider
    result = {"status": "MODEL_PROVIDER_STATUS", "provider": model_provider_status(provider)}
    emit_payload(result, args.format)
    return 0


def run_doctor(args: argparse.Namespace, cfg: Settings) -> int:
    report = build_doctor_report(cfg)
    emit_payload(report, args.format)
    if args.strict and report["status"] != "DOCTOR_OK":
        return 2
    return 0


_NEXT_ACTION_PRIORITIES = {
    "local_release_evidence": 5,
    "billing_visibility": 10,
    "actions_repository_policy": 20,
    "workflow_token_policy": 30,
    "branch_protection": 40,
    "ci_run_admission": 50,
    "current_head_push_startup": 55,
    "startup_probe_admission": 60,
    "check_suite_admission": 70,
    "ci_workflow_registration": 80,
    "startup_probe_registration": 90,
    "support_bundle": 100,
}


_NEXT_ACTION_REASONS = {
    "local_release_evidence": "The release dashboard must be open or ready before hosted remediation can be treated as the only remaining lane.",
    "actions_repository_policy": "Repository Actions policy must allow workflows before hosted CI can be trusted.",
    "workflow_token_policy": "Workflow token permissions must be visible and acceptable for release governance.",
    "ci_workflow_registration": "The primary CI workflow must be registered before run admission can be proven.",
    "startup_probe_registration": "The startup probe must be registered to isolate hosted runner startup from project code.",
    "ci_run_admission": "The current-head CI run must create jobs and finish successfully before hosted governance can pass.",
    "current_head_push_startup": "Current-head push runs failed before jobs and must be adjudicated before hosted governance can pass.",
    "startup_probe_admission": "The startup probe must create jobs so startup failures are not mistaken for project test failures.",
    "check_suite_admission": "GitHub check suites must expose check runs for current-head workflow evidence.",
    "billing_visibility": "Billing visibility is needed to adjudicate hosted startup failures before jobs.",
    "branch_protection": "Branch-protection status must be visible before the governed release lane can be certified.",
    "support_bundle": "A current support bundle preserves exact evidence for GitHub or account-policy escalation.",
}


def _git_output(cfg: Settings, args: list[str]) -> tuple[bool, str]:
    return _command_output(cfg, ["git", *args])


def _subprocess_permission_denial(cfg: Settings, args: Sequence[str], *, subject: str) -> str | None:
    capabilities = ["subprocess.execute", *(["network.public_http"] if args and args[0] == "gh" else [])]
    for capability in capabilities:
        try:
            require_permission(
                PermissionRequest(
                    capability=capability,
                    subject=subject,
                    target=args[0] if args else None,
                    origin="operator",
                ),
                cfg=cfg,
            )
        except PermissionEngineError as exc:
            return f"{exc.status}: {exc.detail}"
    return None


def _command_output(cfg: Settings, args: list[str]) -> tuple[bool, str]:
    denial = _subprocess_permission_denial(cfg, args, subject="cli.command_output")
    if denial:
        return False, denial
    try:
        proc = subprocess.run(
            args,
            cwd=cfg.project_root,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
        )
    except OSError as exc:
        return False, str(exc)
    return proc.returncode == 0, proc.stdout.strip()


def _release_handoff_certification_command(
    step_id: str,
    command: list[str],
    cfg: Settings,
    *,
    timeout_seconds: int = 0,
) -> dict[str, Any]:
    timeout = timeout_seconds if timeout_seconds > 0 else None
    started_utc = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    started = time.monotonic()
    denial = _subprocess_permission_denial(cfg, command, subject=f"cli.release_handoff.{step_id}")
    if denial:
        return {
            "step_id": step_id,
            "status": "FAIL",
            "returncode": None,
            "command": " ".join(command),
            "detail": denial,
            "output_tail": [],
            "timed_out": False,
            "started_utc": started_utc,
            "ended_utc": started_utc,
            "elapsed_seconds": 0.0,
        }
    try:
        proc = subprocess.run(
            command,
            cwd=cfg.project_root,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        ended_utc = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        elapsed_seconds = round(max(0.0, time.monotonic() - started), 3)
        output = (exc.output or "").strip() if isinstance(exc.output, str) else ""
        output_lines = output.splitlines()
        return {
            "step_id": step_id,
            "status": "FAIL",
            "returncode": None,
            "command": " ".join(command),
            "detail": f"TIMEOUT_AFTER_SECONDS:{timeout_seconds}",
            "output_tail": output_lines[-20:],
            "timed_out": True,
            "started_utc": started_utc,
            "ended_utc": ended_utc,
            "elapsed_seconds": elapsed_seconds,
        }
    ended_utc = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    elapsed_seconds = round(max(0.0, time.monotonic() - started), 3)
    output = proc.stdout.strip()
    output_lines = output.splitlines()
    return {
        "step_id": step_id,
        "status": "PASS" if proc.returncode == 0 else "FAIL",
        "returncode": proc.returncode,
        "command": " ".join(command),
        "detail": output_lines[-1] if output_lines else f"returncode={proc.returncode}",
        "output_tail": output_lines[-20:],
        "timed_out": False,
        "started_utc": started_utc,
        "ended_utc": ended_utc,
        "elapsed_seconds": elapsed_seconds,
    }


def _redact_remote_url(remote_url: str) -> str:
    if "://" not in remote_url:
        return remote_url
    scheme, rest = remote_url.split("://", 1)
    if "@" not in rest:
        return remote_url
    return f"{scheme}://<redacted>@{rest.split('@', 1)[1]}"


def _certification_gate(name: str, status: str, detail: str) -> dict[str, str]:
    return {"name": name, "status": status, "detail": detail}


def _git_branch_for_head(cfg: Settings, head_sha: str | None) -> tuple[bool, str]:
    branch_ok, branch = _git_output(cfg, ["branch", "--show-current"])
    if branch_ok and branch:
        return True, branch
    if not head_sha:
        return False, ""

    remote_ok, remote_ref = _git_output(cfg, ["symbolic-ref", "--short", "refs/remotes/origin/HEAD"])
    if not remote_ok or not remote_ref.startswith("origin/"):
        return False, ""
    remote_head_ok, remote_head = _git_output(cfg, ["rev-parse", remote_ref])
    if not remote_head_ok or remote_head != head_sha:
        return False, ""
    return True, remote_ref.removeprefix("origin/")


def _git_upstream_for_head(
    cfg: Settings,
    head_sha: str | None,
    branch: str | None,
) -> tuple[bool, str]:
    upstream_ok, upstream = _git_output(
        cfg,
        ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
    )
    if upstream_ok and upstream:
        return True, upstream
    if not head_sha or not branch:
        return False, ""

    remote_ok, remote_ref = _git_output(cfg, ["symbolic-ref", "--short", "refs/remotes/origin/HEAD"])
    if not remote_ok or remote_ref != f"origin/{branch}":
        return False, ""
    remote_head_ok, remote_head = _git_output(cfg, ["rev-parse", remote_ref])
    if not remote_head_ok or remote_head != head_sha:
        return False, ""
    return True, remote_ref


def build_certification_status(
    cfg: Settings,
    *,
    include_github: bool = False,
    github_workflow: str = "CI",
) -> dict[str, Any]:
    audit = build_product_audit(cfg)
    doctor = build_doctor_report(cfg)
    validation = validate_project_json(cfg)

    head_ok, head_sha = _git_output(cfg, ["rev-parse", "HEAD"])
    branch_ok, branch = _git_branch_for_head(cfg, head_sha if head_ok else None)
    status_ok, worktree_status = _git_output(cfg, ["status", "--short"])
    tags_ok, tags_output = _git_output(cfg, ["tag", "--points-at", "HEAD"])
    upstream_ok, upstream = _git_upstream_for_head(
        cfg,
        head_sha if head_ok else None,
        branch if branch_ok else None,
    )
    remote_ok, remote_url = _git_output(cfg, ["remote", "get-url", "origin"])

    tags_at_head = [line for line in tags_output.splitlines() if line.strip()] if tags_ok else []
    worktree_clean = status_ok and not worktree_status
    repo = _github_repo_from_origin(remote_url if remote_ok else None)

    gates = [
        _certification_gate(
            "product_audit",
            "PASS" if audit.get("status") == "PRODUCT_AUDIT_OK" else "FAIL",
            str(audit.get("status")),
        ),
        _certification_gate(
            "doctor",
            "PASS" if doctor.get("status") == "DOCTOR_OK" else "WARN" if doctor.get("status") == "DOCTOR_WARN" else "FAIL",
            str(doctor.get("status")),
        ),
        _certification_gate(
            "json_validation",
            "PASS" if validation.get("status") == "JSON_OK" else "FAIL",
            str(validation.get("status")),
        ),
        _certification_gate(
            "git_repository",
            "PASS" if head_ok else "WARN",
            head_sha if head_ok else "git metadata unavailable",
        ),
        _certification_gate(
            "worktree_clean",
            "PASS" if worktree_clean else "FAIL" if status_ok else "WARN",
            "clean" if worktree_clean else worktree_status or "git status unavailable",
        ),
        _certification_gate(
            "baseline_tag",
            "PASS" if tags_at_head else "WARN",
            ",".join(tags_at_head) if tags_at_head else "no tag points at HEAD",
        ),
        _certification_gate(
            "upstream",
            "PASS" if upstream_ok else "WARN",
            upstream if upstream_ok else "no upstream configured",
        ),
    ]
    github: dict[str, Any] = {"enabled": False}
    if include_github:
        github, github_gates = build_github_governance_status(
            cfg,
            repo=repo,
            branch=branch if branch_ok else None,
            head_sha=head_sha if head_ok else None,
            tags_at_head=tags_at_head,
            workflow_name=github_workflow,
        )
        gates.extend(github_gates)

    failed = [gate for gate in gates if gate["status"] == "FAIL"]
    warned = [gate for gate in gates if gate["status"] == "WARN"]
    status = "CERTIFICATION_FAIL" if failed else "CERTIFICATION_WARN" if warned else "CERTIFICATION_READY"

    git_payload = {
        "branch": branch if branch_ok else None,
        "head_sha": head_sha if head_ok else None,
        "tags_at_head": tags_at_head,
        "worktree_clean": worktree_clean if status_ok else None,
        "upstream": upstream if upstream_ok else None,
        "origin": _redact_remote_url(remote_url) if remote_ok else None,
    }
    ref = tags_at_head[0] if tags_at_head else head_sha if head_ok else "main"
    return {
        "status": status,
        "version": package_version(),
        "project_root": str(cfg.project_root),
        "git": git_payload,
        "gates": gates,
        "doctor_status": doctor.get("status"),
        "product_audit_status": audit.get("status"),
        "json_status": validation.get("status"),
        "github": github,
        "next_commands": [
            "python3 scripts/certify_release.py",
            f"python3 scripts/certify_fresh_clone.py --ref {ref}",
        ],
    }


def run_offline_manifest(args: argparse.Namespace, cfg: Settings) -> int:
    payload = build_offline_manifest(system_offline=args.assume_offline)
    if args.format == "text":
        print(payload["status"])
        print(" ".join(f"{key}={value}" for key, value in payload["counts"].items()))
        for row in payload["capabilities"]:
            print(f"{row['state_now']} {row['capability']}")
        return 0
    emit_payload(payload, args.format)
    return 0


def run_security_status(args: argparse.Namespace, cfg: Settings) -> int:
    result = build_security_report(cfg, bind_host=args.host)
    emit_payload(result, args.format)
    return 0 if result.get("status") != "SECURITY_FAIL" else 2


def run_index_status(args: argparse.Namespace, cfg: Settings) -> int:
    result = get_index_status(cfg)
    emit_payload(result, args.format)
    return 0 if result.get("status") == "INDEX_OK" else 2


def prompt_for_directory_grant(root: Path, cfg: Settings) -> dict[str, Any]:
    if not sys.stdin.isatty():
        raise MucaroCLIError(
            "ERROR_PERMISSION_CONFIRMATION_REQUIRED",
            f"Run `mucaro permissions grant {root} --yes` before ingesting this path.",
        )
    print(f"Allow Mucaro AI to access files under: {root}? [y/N] ", end="", file=sys.stderr)
    answer = sys.stdin.readline().strip().lower()
    if answer not in {"y", "yes"}:
        raise MucaroCLIError("ERROR_DIRECTORY_PERMISSION_DENIED", str(root))
    try:
        return grant_directory(root, cfg, granted_by="cli_prompt", reason="ingest --grant-directory-access")
    except DirectoryPermissionError as exc:
        raise MucaroCLIError(exc.status, exc.detail) from exc


def run_plan(args: argparse.Namespace, cfg: Settings) -> int:
    del cfg
    result = analyze_task(
        " ".join(args.request),
        inputs_available=args.input,
        approval_state=args.approval_state,
    )
    emit_payload(result, args.format)
    return 0


def run_validate(args: argparse.Namespace, cfg: Settings) -> int:
    result = validate_project_json(cfg)
    emit_payload(result, args.format)
    return 0 if result.get("status") == "JSON_OK" else 2


def run_tui(args: argparse.Namespace, cfg: Settings) -> int:
    try:
        if args.snapshot:
            snapshot = build_terminal_snapshot(
                conversation_id=args.conversation,
                view=args.view,
                cfg=cfg,
            )
            print(
                render_terminal_snapshot(
                    snapshot,
                    width=args.width,
                    height=args.height,
                    mode=args.mode,
                )
            )
            return 0
        return run_terminal_ui(
            cfg=cfg,
            conversation_id=args.conversation,
            view=args.view,
            mode=args.mode,
        )
    except (TerminalUIError, TerminalProjectionError) as exc:
        raise MucaroCLIError(exc.status, exc.detail) from exc


def run_serve(args: argparse.Namespace, cfg: Settings) -> int:
    import uvicorn

    try:
        enforce_startup_security(cfg, bind_host=args.host)
    except SecurityProfileError as exc:
        emit_error(exc.status, exc.detail)
        return 2
    from . import model_api, model_api_settings

    asked = args.model_api or args.model_api_port is not None or _model_api_enabled_by_environment()
    if asked and args.reload:
        # With --reload the service runs in a child process, and loaded models belong to that process.
        emit_error("ERROR_MODEL_API_NOT_WITH_RELOAD", "The model API cannot be started together with --reload.")
        return 2
    if args.reload:
        os.environ[model_api_settings.RELOAD_ENV] = "1"
    else:
        os.environ.pop(model_api_settings.RELOAD_ENV, None)
    try:
        # A flag or the environment turns it on; otherwise the switch saved from Settings decides.
        listener = model_api.CONTROL.start(cfg, port=args.model_api_port) if asked else model_api_settings.start_if_saved(cfg)
    except model_api.ModelApiListenerError as exc:
        # The Mucaro service itself still starts.
        emit_error(exc.status, exc.detail)
    else:
        if listener is not None:
            print(f"MODEL_API_LISTENING {listener.url}", file=sys.stderr, flush=True)
    # uvicorn shuts down on SIGTERM and then delivers the signal again. Without a handler of our own that second
    # delivery ends the process at once, before the engines below are stopped.
    with contextlib.suppress(ValueError):  # not the main thread
        signal.signal(signal.SIGTERM, _exit_on_terminate)
    try:
        uvicorn.run("backend.app.main:app", host=args.host, port=args.port, reload=args.reload)
    finally:
        model_api.CONTROL.stop()
        shutdown_engines()
    return 0


def _exit_on_terminate(_signum: int, _frame: object) -> None:
    raise SystemExit(143)


def _model_api_enabled_by_environment() -> bool:
    return (os.getenv("MUCARO_AI_MODEL_API") or "").strip().lower() in {"1", "true", "yes", "on"}


def main(argv: Sequence[str] | None = None, cfg: Settings = settings) -> int:
    parser = build_parser()
    effective_argv = list(argv) if argv is not None else sys.argv[1:]
    if not effective_argv:
        effective_argv = ["tui"]
    args = parser.parse_args(effective_argv)
    try:
        return args.handler(args, cfg)
    except MucaroCLIError as exc:
        emit_error(exc.status, exc.detail, getattr(args, "format", "json"))
        return exc.exit_code
    except ModelProviderError as exc:
        emit_error(exc.status, exc.detail, getattr(args, "format", "json"))
        return 2
    except (ModelStoreError, EngineError) as exc:
        emit_error(exc.status, exc.detail, getattr(args, "format", "json"))
        return 2
    except DirectoryPermissionError as exc:
        emit_error(exc.status, exc.detail, getattr(args, "format", "json"))
        return 2
    except PermissionLeaseError as exc:
        emit_error(exc.status, exc.detail, getattr(args, "format", "json"))
        return 2
    except (ParseError, IngestLimitError) as exc:
        emit_error(exc.status, str(exc), getattr(args, "format", "json"))
        return 2
    except ValueError as exc:
        emit_error("ERROR_INVALID_INPUT", str(exc), getattr(args, "format", "json"))
        return 2
    except OSError as exc:
        emit_error("ERROR_FILESYSTEM", str(exc), getattr(args, "format", "json"))
        return 2


if __name__ in {"__main__", "__mp_main__"}:
    # Run as a module, this file is __main__, or __mp_main__ in a child process such as `serve --reload`.
    # The handlers below import backend.app.cli, so load that copy first and run the command from it.
    from .cli import main as canonical_main

    if __name__ == "__main__":
        raise SystemExit(canonical_main())



# Read as cli.<name> by the command modules and by tests (which also patch them here).

from .cli_commands.certify import (
    run_capability_contracts,
    run_capability_validate_coding_report,
    run_capability_validate_execution_report,
    run_capability_validate_gis_report,
    run_capability_validate_ocr_report,
    run_capability_validate_retrieval_output,
    run_capability_validate_web_snapshot,
    run_certify_answer_trace_quality,
    run_certify_gis_quality,
    run_certify_github_actions,
    run_certify_operator_workflow,
    run_certify_retrieval_quality,
    run_certify_status,
    run_contracts_list,
    run_contracts_validate,
    run_eval_answer_trace,
    run_eval_gis,
    run_eval_retrieval,
)

# Command handlers live in backend/app/cli_commands/; imported last so they can import from this module.
# Every moved name is re-exported, so cli.<name> keeps working for callers and for tests that patch it.
from .cli_commands.gis import (
    _resolve_project_path,  # noqa: F401
    _run_gis_report,  # noqa: F401
    run_gis_clip_bbox,
    run_gis_clip_raster,
    run_gis_compare,
    run_gis_condition_depressions,
    run_gis_csv_points,
    run_gis_derive_d8_flow,
    run_gis_derive_hillshade,
    run_gis_derive_terrain,
    run_gis_filter_bbox,
    run_gis_inspect,
    run_gis_inspect_raster,
    run_gis_inspect_vector,
    run_gis_map_export_manifest,
    run_gis_map_render_validate,
    run_gis_measure,
    run_gis_measure_ellipsoidal,
    run_gis_overlay,
    run_gis_point_in_polygon,
    run_gis_repair_topology,
    run_gis_reproject,
    run_gis_reproject_crs,
    run_gis_resample_raster,
    run_gis_sample_raster,
    run_gis_validate_corpus,
    run_gis_vector_raster,
    run_gis_zonal_stats,
)
from .cli_commands.governance import (
    _confirm_permission_lease,  # noqa: F401
    run_audit_completion,
    run_audit_product,
    run_audit_roadmap,
    run_memory_delete,
    run_memory_disable,
    run_memory_enable,
    run_memory_export,
    run_memory_list,
    run_memory_remember,
    run_permissions_check,
    run_permissions_grant,
    run_permissions_lease_grant,
    run_permissions_lease_list,
    run_permissions_lease_revoke,
    run_permissions_list,
    run_permissions_revoke,
    run_tools_approve,
    run_tools_audit,
    run_tools_cancel,
    run_tools_deny,
    run_tools_list,
    run_tools_request,
    run_tools_requests,
    run_tools_run,
    run_tools_verify_audit,
)
from .cli_commands.library import (
    run_conversations_ask,
    run_conversations_create,
    run_conversations_delete,
    run_conversations_list,
    run_conversations_rename,
    run_conversations_show,
    run_ocr_analyze,
    run_ocr_calibrate,
    run_ocr_structure,
    run_runs_context,
    run_runs_list,
    run_runs_show,
    run_runs_summary,
    run_sources_delete,
    run_sources_ingest_web_snapshot,
    run_sources_list,
    run_sources_reindex,
)
from .cli_commands.package import (
    run_package_app_store_audit,
    run_package_build,
    run_package_distribution_manifest,
    run_package_macos_app,
    run_package_portable_install,
    run_package_portable_macos_app,
    run_package_portable_runtime,
    run_package_status,
    run_package_verify,
)
from .cli_commands.release import (
    _artifact_export,  # noqa: F401
    _audit_status,  # noqa: F401
    _audit_status_from_value,  # noqa: F401
    _build_release_next_actions_support_copy,  # noqa: F401
    _check_detail,  # noqa: F401
    _check_status,  # noqa: F401
    _classify_latest_run,  # noqa: F401
    _classify_startup_probe,  # noqa: F401
    _commit_check_suites,  # noqa: F401
    _compact_id_list,  # noqa: F401
    _completion_hosted_governance_evidence,  # noqa: F401
    _completion_requirement,  # noqa: F401
    _completion_requirement_by_id,  # noqa: F401
    _completion_requirement_from_product,  # noqa: F401
    _current_head_startup_failure_runs,  # noqa: F401
    _emit_release_scope_text,  # noqa: F401
    _expected_handoff_path,  # noqa: F401
    _find_remote_tag_commit,  # noqa: F401
    _format_gh_error,  # noqa: F401
    _gate_by_name,  # noqa: F401
    _gh_error_required_scope,  # noqa: F401
    _gh_json,  # noqa: F401
    _github_actions_check_suite_blocker,  # noqa: F401
    _github_actions_check_suite_counts,  # noqa: F401
    _github_actions_support_summary,  # noqa: F401
    _github_repo_from_origin,
    _github_startup_blocker,  # noqa: F401
    _hosted_step,  # noqa: F401
    _incident_packet_copy_lines,  # noqa: F401
    _is_hex_sha,  # noqa: F401
    _latest_workflow_run,  # noqa: F401
    _open_if_not_pass,  # noqa: F401
    _parse_utc_timestamp,  # noqa: F401
    _product_requirement_row,  # noqa: F401
    _receipt_state,  # noqa: F401
    _release_handoff_slowest_steps,  # noqa: F401
    _release_next_action_from_step,  # noqa: F401
    _release_state,  # noqa: F401
    _release_state_evidence,  # noqa: F401
    _release_state_row,  # noqa: F401
    _release_state_status,  # noqa: F401
    _remote_branch_check,  # noqa: F401
    _requirement_status,  # noqa: F401
    _run_evidence,  # noqa: F401
    _run_failed_before_jobs,  # noqa: F401
    _run_summary,  # noqa: F401
    _selected_release_handoff_refresh_steps,  # noqa: F401
    _sha256_file,  # noqa: F401
    _support_copy_line_value,  # noqa: F401
    _support_copy_value,  # noqa: F401
    _utc_now,  # noqa: F401
    _workflow_run_jobs_count,  # noqa: F401
    build_completion_audit_report,  # noqa: F401
    build_github_actions_diagnostic_status,  # noqa: F401
    build_github_governance_status,
    build_release_dashboard_report,  # noqa: F401
    build_release_governance_report,  # noqa: F401
    build_release_handoff_report,  # noqa: F401
    build_release_hosted_governance_report,  # noqa: F401
    build_release_incident_packet,  # noqa: F401
    build_release_next_actions_report,  # noqa: F401
    build_release_state_report,  # noqa: F401
    build_release_support_bundle,  # noqa: F401
    ensure_release_governance_report_for_support_bundle,  # noqa: F401
    run_flagpole_inventory_generate,
    run_flagpole_inventory_verify,
    run_release_dashboard,
    run_release_governance_report,
    run_release_handoff,
    run_release_handoff_certification_refresh,  # noqa: F401
    run_release_hosted_governance,
    run_release_incident_packet,
    run_release_next_actions,
    run_release_receipt_show,
    run_release_receipts,
    run_release_scope_freeze,
    run_release_scope_snapshot,
    run_release_scope_status,
    run_release_scope_validate,
    run_release_state,
    run_release_support_bundle,
    verify_release_governance_report,  # noqa: F401
    verify_release_incident_packet,  # noqa: F401
    verify_release_next_actions_report,  # noqa: F401
    verify_release_support_bundle,  # noqa: F401
    write_release_governance_report,  # noqa: F401
    write_release_handoff_refresh_log,  # noqa: F401
    write_release_incident_packet,  # noqa: F401
    write_release_next_actions_report,  # noqa: F401
)
from .ocr_analysis import (
    OCRAnalysisError,  # noqa: F401
    analyze_image_ocr,  # noqa: F401
)
from .ocr_pdf import analyze_pdf_ocr  # noqa: F401
from .packaging import (
    build_distribution_manifest,  # noqa: F401
    build_package_status,  # noqa: F401
    verify_distribution_manifest,  # noqa: F401
)
from .portable_runtime import build_portable_macos_app  # noqa: F401
from .portable_runtime_source import (
    inspect_runtime_archive,  # noqa: F401
    materialize_portable_runtime,  # noqa: F401
    verify_materialized_runtime,  # noqa: F401
)
from .release_receipts import list_release_receipts  # noqa: F401
from .work_runs import (
    RunError,  # noqa: F401
    get_run,  # noqa: F401
)
