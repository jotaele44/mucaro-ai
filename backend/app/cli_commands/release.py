"""`mucaro` commands: Release state, receipts, dashboards, bundles and GitHub release checks.

Moved verbatim from backend/app/cli.py, which re-exports every name here. Names tests patch on cli are read as _cli.<name>."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .. import cli as _cli
from ..cli import (
    _NEXT_ACTION_PRIORITIES,
    _NEXT_ACTION_REASONS,
    GOVERNANCE_REPORT_DIR,
    GOVERNANCE_REPORT_SCHEMA_VERSION,
    HOSTED_INCIDENT_PACKET_DIR,
    HOSTED_INCIDENT_PACKET_SCHEMA_VERSION,
    NEXT_ACTIONS_DIR,
    NEXT_ACTIONS_SCHEMA_VERSION,
    RELEASE_HANDOFF_REFRESH_STEPS,
    RELEASE_REFRESH_LOG_DIR,
    RELEASE_REFRESH_LOG_SCHEMA_VERSION,
    SUPPORT_BUNDLE_DIR,
    SUPPORT_BUNDLE_SCHEMA_VERSION,
    MucaroCLIError,
    _certification_gate,
    _git_branch_for_head,
    emit_payload,
    package_version,
)
from ..config import Settings
from ..flagpole_inventory import dirty_paths
from ..flagpole_inventory import generate as generate_flagpole_inventory
from ..flagpole_inventory import validate as validate_flagpole_inventory
from ..flagpole_inventory import validate_schema as validate_flagpole_inventory_schema
from ..flagpole_inventory import verify_receipt as verify_flagpole_receipt
from ..flagpole_inventory import write_inventory as write_flagpole_inventory
from ..packaging import DISTRIBUTION_MANIFEST_DIR, REQUIRED_DISTRIBUTION_RECEIPTS
from ..release_receipts import find_release_receipt, load_release_receipt, summarize_release_receipts
from ..release_scope import (
    capture_state_snapshot,
    compute_release_status,
    freeze_release_scope,
    validate_release_scope,
    write_state_snapshot,
    write_status_doc,
)


def run_flagpole_inventory_generate(args: argparse.Namespace, cfg: Settings) -> int:
    output = Path(args.output)
    if not output.is_absolute():
        output = cfg.project_root / output
    inventory = write_flagpole_inventory(cfg.project_root, output)
    emit_payload(
        {
            "status": "FLAGPOLE_INVENTORY_WRITTEN",
            "output": str(output),
            "source_sha": inventory["source_sha"],
            "file_count": inventory["file_count"],
            "inventory_sha256": inventory["inventory_sha256"],
        },
        args.format,
    )
    return 0


def run_flagpole_inventory_verify(args: argparse.Namespace, cfg: Settings) -> int:
    errors: list[str] = []
    if args.require_clean:
        errors.extend(f"DIRTY_PATH:{path}" for path in dirty_paths(cfg.project_root))
    schema_path = cfg.project_root / "schemas" / "flagpole_inventory.schema.json"
    if args.inventory:
        path = Path(args.inventory)
        if not path.is_absolute():
            path = cfg.project_root / path
        mode = "RECEIPT"
        try:
            inventory = json.loads(path.read_text(encoding="utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            inventory = None
            errors.append("INVENTORY_NOT_JSON")
        if inventory is not None and not isinstance(inventory, dict):
            errors.append("INVENTORY_NOT_OBJECT")
        if isinstance(inventory, dict):
            # Semantic verification assumes the schema's shape; a malformed receipt stops at its schema errors.
            schema_errors = validate_flagpole_inventory_schema(inventory, schema_path)
            errors.extend(schema_errors)
            if not schema_errors:
                errors.extend(verify_flagpole_receipt(cfg.project_root, inventory))
    else:
        inventory = generate_flagpole_inventory(cfg.project_root)
        mode = "HEAD_SELF_CONSISTENCY"
        errors.extend(validate_flagpole_inventory_schema(inventory, schema_path))
        errors.extend(validate_flagpole_inventory(cfg.project_root, inventory))
    emit_payload(
        {
            "status": "FLAGPOLE_INVENTORY_OK" if not errors else "FLAGPOLE_INVENTORY_FAILED",
            "mode": mode,
            "source_sha": inventory.get("source_sha") if isinstance(inventory, dict) else None,
            "file_count": inventory.get("file_count") if isinstance(inventory, dict) else None,
            "errors": errors,
        },
        args.format,
    )
    for error in errors if args.format == "text" else []:
        print(error, file=sys.stderr)
    return 0 if not errors else 2


def run_release_state(args: argparse.Namespace, cfg: Settings) -> int:
    report = _cli.build_release_state_report(
        cfg,
        include_github=args.include_github,
        github_workflow=args.github_workflow,
    )
    emit_payload(report, args.format)
    if args.strict and report["status"] != "RELEASE_STATE_READY":
        return 2
    return 0


def build_release_governance_report(
    cfg: Settings,
    *,
    github_workflow: str = "CI",
    probe_workflow: str = "CI Startup Probe",
) -> dict[str, Any]:
    release_state = _cli.build_release_state_report(
        cfg,
        include_github=True,
        github_workflow=github_workflow,
    )
    github_actions = build_github_actions_diagnostic_status(
        cfg,
        workflow_name=github_workflow,
        probe_workflow_name=probe_workflow,
    )
    product_audit = _cli.build_product_audit(cfg)
    package = _cli.build_package_status(cfg.project_root)
    git_payload = release_state.get("git", {}) if isinstance(release_state.get("git"), dict) else {}
    head_sha = git_payload.get("head_sha")
    receipts = _cli.list_release_receipts(cfg.project_root)
    current_head_receipts = [row for row in receipts if row.get("head_sha") == head_sha]
    states = release_state.get("states", [])
    github_state = next(
        (state for state in states if isinstance(state, dict) and state.get("state") == "GITHUB_GOVERNANCE_OPEN"),
        {},
    )
    governed_state = next(
        (state for state in states if isinstance(state, dict) and state.get("state") == "GOVERNED_RELEASE_READY"),
        {},
    )
    startup_blocker = github_actions.get("startup_blocker", {})
    support_summary = github_actions.get("support_summary", {})
    next_commands = [str(command) for command in release_state.get("next_commands", [])]
    next_actions: list[str] = []
    for action in github_actions.get("next_actions", []):
        next_actions.append(str(action))
    governed_ready = release_state.get("status") == "RELEASE_STATE_READY" and governed_state.get("status") == "PASS"
    return {
        "status": "GOVERNANCE_REPORT_READY" if governed_ready else "GOVERNANCE_REPORT_OPEN",
        "version": package_version(),
        "project_root": str(cfg.project_root),
        "current_state": release_state.get("current_state"),
        "head_sha": head_sha,
        "tags_at_head": git_payload.get("tags_at_head", []),
        "release_state_status": release_state.get("status"),
        "product_audit_status": product_audit.get("status"),
        "product_audit_counts": product_audit.get("counts"),
        "package_status": package.get("status"),
        "certification_status": release_state.get("certification_status"),
        "github_actions_status": github_actions.get("status"),
        "github_governance_evidence": github_state.get("evidence"),
        "governed_release_evidence": governed_state.get("evidence"),
        "startup_blocker": startup_blocker,
        "github_support_summary": support_summary,
        "git": git_payload,
        "release_states": release_state.get("states", []),
        "github_actions": github_actions,
        "current_head_receipts_summary": summarize_release_receipts(current_head_receipts),
        "current_head_receipts": current_head_receipts,
        "next_commands": sorted(set(next_commands)),
        "next_actions": sorted(set(next_actions)),
    }


def write_release_governance_report(
    cfg: Settings,
    report: dict[str, Any],
    *,
    output_path: Path | None = None,
) -> dict[str, Any]:
    head_sha = str(report.get("head_sha") or "unknown")
    path = output_path or cfg.project_root / GOVERNANCE_REPORT_DIR / f"governance-report-{head_sha[:12]}.json"
    if not path.is_absolute():
        path = cfg.project_root / path
    path.parent.mkdir(parents=True, exist_ok=True)
    artifact = {
        "schema_version": GOVERNANCE_REPORT_SCHEMA_VERSION,
        "created_utc": _utc_now(),
        "report": report,
    }
    path.write_text(json.dumps(artifact, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {
        "path": str(path),
        "sha256": _sha256_file(path),
        "size_bytes": path.stat().st_size,
        "schema_version": GOVERNANCE_REPORT_SCHEMA_VERSION,
    }


def ensure_release_governance_report_for_support_bundle(
    cfg: Settings,
    *,
    github_workflow: str = "CI",
    probe_workflow: str = "CI Startup Probe",
) -> dict[str, Any]:
    head_ok, head_sha = _cli._git_output(cfg, ["rev-parse", "HEAD"])
    if not head_ok or not _is_hex_sha(head_sha):
        return {
            "status": "GOVERNANCE_REPORT_ENSURE_FAILED",
            "path": None,
            "created": False,
            "checks": [
                _certification_gate(
                    "current_head",
                    "FAIL",
                    head_sha if head_ok else head_sha or "unavailable",
                )
            ],
        }

    path = _expected_handoff_path(cfg.project_root, GOVERNANCE_REPORT_DIR, "governance-report", head_sha)
    existing = _cli.verify_release_governance_report(cfg, path, require_current_head=True)
    if existing.get("status") == "GOVERNANCE_REPORT_VERIFIED":
        return {
            "status": "GOVERNANCE_REPORT_READY_FOR_SUPPORT",
            "path": str(path),
            "created": False,
            "verification": existing,
            "checks": [_certification_gate("governance_report", "PASS", f"verified {path}")],
        }

    report = _cli.build_release_governance_report(
        cfg,
        github_workflow=github_workflow,
        probe_workflow=probe_workflow,
    )
    export = write_release_governance_report(cfg, report)
    verification = _cli.verify_release_governance_report(
        cfg,
        Path(str(export["path"])),
        require_current_head=True,
        expected_sha256=str(export["sha256"]),
    )
    verified = verification.get("status") == "GOVERNANCE_REPORT_VERIFIED"
    return {
        "status": "GOVERNANCE_REPORT_READY_FOR_SUPPORT" if verified else "GOVERNANCE_REPORT_ENSURE_FAILED",
        "path": str(export["path"]),
        "created": True,
        "export": export,
        "verification": verification,
        "checks": [
            _certification_gate(
                "governance_report",
                "PASS" if verified else "FAIL",
                f"{verification.get('status')} {export['path']}",
            )
        ],
    }


def _parse_utc_timestamp(value: Any) -> tuple[bool, str]:
    if not isinstance(value, str) or not value:
        return False, "missing created_utc"
    normalized = value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return False, f"invalid created_utc={value}"
    if parsed.tzinfo is None:
        return False, "created_utc missing timezone"
    return True, value


def _is_hex_sha(value: Any, *, length: int = 40) -> bool:
    return isinstance(value, str) and len(value) == length and all(char in "0123456789abcdef" for char in value)


def verify_release_governance_report(
    cfg: Settings,
    artifact_path: Path,
    *,
    require_current_head: bool = False,
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    path = artifact_path if artifact_path.is_absolute() else cfg.project_root / artifact_path
    checks: list[dict[str, str]] = []
    artifact: dict[str, Any] | None = None
    artifact_sha256: str | None = None
    artifact_size_bytes: int | None = None

    if path.exists() and path.is_file():
        checks.append(_certification_gate("artifact_exists", "PASS", str(path)))
        artifact_sha256 = _sha256_file(path)
        artifact_size_bytes = path.stat().st_size
        checks.append(_certification_gate("artifact_sha256", "PASS", artifact_sha256))
        if expected_sha256:
            expected = expected_sha256.strip().lower()
            checks.append(
                _certification_gate(
                    "expected_sha256",
                    "PASS" if artifact_sha256 == expected else "FAIL",
                    f"expected={expected} actual={artifact_sha256}",
                )
            )
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            checks.append(_certification_gate("artifact_json", "FAIL", str(exc)))
            loaded = None
        if isinstance(loaded, dict):
            artifact = loaded
            checks.append(_certification_gate("artifact_json", "PASS", "valid JSON object"))
        elif loaded is not None:
            checks.append(_certification_gate("artifact_json", "FAIL", "top-level JSON value is not an object"))
    else:
        checks.append(_certification_gate("artifact_exists", "FAIL", str(path)))

    report: dict[str, Any] | None = None
    if artifact is not None:
        schema_version = artifact.get("schema_version")
        checks.append(
            _certification_gate(
                "schema_version",
                "PASS" if schema_version == GOVERNANCE_REPORT_SCHEMA_VERSION else "FAIL",
                str(schema_version),
            )
        )
        created_ok, created_detail = _parse_utc_timestamp(artifact.get("created_utc"))
        checks.append(_certification_gate("created_utc", "PASS" if created_ok else "FAIL", created_detail))
        raw_report = artifact.get("report")
        if isinstance(raw_report, dict):
            report = raw_report
            checks.append(_certification_gate("report_payload", "PASS", "report object present"))
        else:
            checks.append(_certification_gate("report_payload", "FAIL", "report object missing"))

    head_sha: str | None = None
    if report is not None:
        raw_head_sha = report.get("head_sha")
        if _is_hex_sha(raw_head_sha):
            head_sha = str(raw_head_sha)
            checks.append(_certification_gate("report_head_sha", "PASS", head_sha))
        else:
            checks.append(_certification_gate("report_head_sha", "FAIL", str(raw_head_sha)))

        status = report.get("status")
        checks.append(
            _certification_gate(
                "report_status",
                "PASS" if status in {"GOVERNANCE_REPORT_READY", "GOVERNANCE_REPORT_OPEN"} else "FAIL",
                str(status),
            )
        )
        current_state = report.get("current_state")
        checks.append(
            _certification_gate(
                "current_state",
                "PASS" if isinstance(current_state, str) and bool(current_state) else "FAIL",
                str(current_state),
            )
        )
        receipt_summary = report.get("current_head_receipts_summary")
        checks.append(
            _certification_gate(
                "receipt_summary",
                "PASS" if isinstance(receipt_summary, dict) else "FAIL",
                "present" if isinstance(receipt_summary, dict) else "missing",
            )
        )
        startup_blocker = report.get("startup_blocker")
        checks.append(
            _certification_gate(
                "startup_blocker",
                "PASS" if isinstance(startup_blocker, dict) else "FAIL",
                "present" if isinstance(startup_blocker, dict) else "missing",
            )
        )

    current_head: str | None = None
    if require_current_head:
        head_ok, current_head_output = _cli._git_output(cfg, ["rev-parse", "HEAD"])
        current_head = current_head_output if head_ok else None
        checks.append(
            _certification_gate(
                "current_head_binding",
                "PASS" if head_ok and head_sha == current_head_output else "FAIL",
                f"report_head={head_sha} current_head={current_head_output if head_ok else current_head_output or 'unavailable'}",
            )
        )

    failed = [check for check in checks if check["status"] == "FAIL"]
    return {
        "status": "GOVERNANCE_REPORT_VERIFIED" if not failed else "GOVERNANCE_REPORT_VERIFY_FAILED",
        "project_root": str(cfg.project_root),
        "artifact": {
            "path": str(path),
            "sha256": artifact_sha256,
            "size_bytes": artifact_size_bytes,
            "schema_version": artifact.get("schema_version") if artifact else None,
            "created_utc": artifact.get("created_utc") if artifact else None,
        },
        "head_sha": head_sha,
        "current_head": current_head,
        "checks": checks,
    }


def _release_state_row(release_state: dict[str, Any], state_name: str) -> dict[str, Any]:
    states = release_state.get("states", [])
    if not isinstance(states, list):
        return {}
    return next((state for state in states if isinstance(state, dict) and state.get("state") == state_name), {})


def _expected_handoff_path(root: Path, directory: Path, prefix: str, head_sha: str | None) -> Path:
    head_prefix = str(head_sha or "unknown")[:12]
    return root / directory / f"{prefix}-{head_prefix}.json"


def _remote_branch_check(
    cfg: Settings,
    branch: str | None,
    head_sha: str | None,
    *,
    upstream: str | None = None,
) -> dict[str, Any]:
    if not branch:
        return _certification_gate("remote_branch_binding", "WARN", "branch unavailable")
    if not head_sha:
        return _certification_gate("remote_branch_binding", "WARN", "head SHA unavailable")
    remote_name = "origin"
    remote_branch = branch
    if upstream:
        normalized_upstream = upstream.removeprefix("refs/remotes/")
        if "/" not in normalized_upstream:
            return _certification_gate(
                "remote_branch_binding",
                "WARN",
                f"upstream ref is not remote-qualified: {upstream}",
            )
        remote_name, remote_branch = normalized_upstream.split("/", 1)
    remote_ref = f"refs/heads/{remote_branch}"
    ok, output = _cli._git_output(cfg, ["ls-remote", remote_name, remote_ref])
    if not ok:
        return _certification_gate("remote_branch_binding", "WARN", output or "remote branch lookup failed")
    remote_sha = None
    for line in output.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == remote_ref:
            remote_sha = parts[0]
            break
    if not remote_sha:
        return _certification_gate("remote_branch_binding", "FAIL", f"{remote_name}/{remote_branch} not found")
    return _certification_gate(
        "remote_branch_binding",
        "PASS" if remote_sha == head_sha else "FAIL",
        f"{remote_name}/{remote_branch}={remote_sha} head={head_sha}",
    )


def build_release_dashboard_report(
    cfg: Settings,
    *,
    include_github: bool = False,
    github_workflow: str = "CI",
    probe_workflow: str = "CI Startup Probe",
) -> dict[str, Any]:
    release_state = _cli.build_release_state_report(
        cfg,
        include_github=include_github,
        github_workflow=github_workflow,
    )
    git_payload = release_state.get("git", {}) if isinstance(release_state.get("git"), dict) else {}
    head_sha = git_payload.get("head_sha") if isinstance(git_payload.get("head_sha"), str) else None
    branch = git_payload.get("branch") if isinstance(git_payload.get("branch"), str) else None
    receipts = _cli.list_release_receipts(cfg.project_root)
    current_head_receipts = [row for row in receipts if row.get("head_sha") == head_sha]
    receipt_summary = summarize_release_receipts(current_head_receipts)
    receipt_payloads = release_state.get("receipts", {})
    expected_receipt_types = sorted(receipt_payloads) if isinstance(receipt_payloads, dict) else []
    missing_receipts = [
        receipt_type
        for receipt_type in expected_receipt_types
        if not isinstance(receipt_payloads.get(receipt_type), dict)
    ]

    distribution_path = _expected_handoff_path(
        cfg.project_root,
        DISTRIBUTION_MANIFEST_DIR,
        "distribution-manifest",
        head_sha,
    )
    if distribution_path.exists():
        distribution_manifest = _cli.verify_distribution_manifest(
            distribution_path,
            root=cfg.project_root,
            require_current_head=True,
        )
    else:
        distribution_manifest = {
            "status": "DISTRIBUTION_MANIFEST_MISSING",
            "manifest_path": str(distribution_path),
            "checks": [_certification_gate("manifest_exists", "FAIL", str(distribution_path))],
        }

    governance_path = _expected_handoff_path(
        cfg.project_root,
        GOVERNANCE_REPORT_DIR,
        "governance-report",
        head_sha,
    )
    if governance_path.exists():
        governance_report = _cli.verify_release_governance_report(
            cfg,
            governance_path,
            require_current_head=True,
        )
    else:
        governance_report = {
            "status": "GOVERNANCE_REPORT_MISSING",
            "artifact": {"path": str(governance_path), "sha256": None, "size_bytes": None},
            "checks": [_certification_gate("artifact_exists", "FAIL", str(governance_path))],
        }

    github_actions: dict[str, Any] = {"status": "UNREQUESTED"}
    if include_github:
        github_actions = build_github_actions_diagnostic_status(
            cfg,
            workflow_name=github_workflow,
            probe_workflow_name=probe_workflow,
        )

    upstream = git_payload.get("upstream") if isinstance(git_payload.get("upstream"), str) else None
    remote_branch = _remote_branch_check(cfg, branch, head_sha, upstream=upstream)
    governed_state = _release_state_row(release_state, "GOVERNED_RELEASE_READY")
    github_state = _release_state_row(release_state, "GITHUB_GOVERNANCE_OPEN")
    receipt_expected_count = len(expected_receipt_types)
    receipts_complete = (
        receipt_summary.get("total") == receipt_expected_count
        and receipt_summary.get("valid") == receipt_expected_count
        and not missing_receipts
    )

    checks = [
        _certification_gate("current_head", "PASS" if head_sha else "FAIL", str(head_sha)),
        _certification_gate(
            "worktree_clean",
            "PASS" if git_payload.get("worktree_clean") is True else "FAIL",
            str(git_payload.get("worktree_clean")),
        ),
        _certification_gate(
            "upstream",
            "PASS" if git_payload.get("upstream") else "WARN",
            str(git_payload.get("upstream") or "missing"),
        ),
        remote_branch,
        _certification_gate(
            "tag_at_head",
            "PASS" if git_payload.get("tags_at_head") else "WARN",
            ",".join(git_payload.get("tags_at_head", [])) or "none",
        ),
        _certification_gate(
            "current_head_receipts",
            "PASS" if receipts_complete else "FAIL",
            f"expected={receipt_expected_count} total={receipt_summary.get('total')} "
            f"valid={receipt_summary.get('valid')} missing={','.join(missing_receipts) or 'none'}",
        ),
        _certification_gate(
            "distribution_manifest",
            "PASS" if distribution_manifest.get("status") == "DISTRIBUTION_MANIFEST_VERIFIED" else "FAIL",
            str(distribution_manifest.get("status")),
        ),
        _certification_gate(
            "governance_report",
            "PASS" if governance_report.get("status") == "GOVERNANCE_REPORT_VERIFIED" else "FAIL",
            str(governance_report.get("status")),
        ),
        _certification_gate(
            "release_state",
            "PASS" if release_state.get("status") == "RELEASE_STATE_READY" else "OPEN",
            str(release_state.get("current_state")),
        ),
    ]
    if include_github:
        checks.append(
            _certification_gate(
                "github_actions",
                "PASS" if github_actions.get("status") == "GITHUB_ACTIONS_DIAGNOSTIC_OK" else "OPEN",
                str(github_actions.get("status")),
            )
        )

    hard_failed = [check for check in checks if check.get("status") == "FAIL"]
    open_checks = [check for check in checks if check.get("status") in {"OPEN", "WARN"}]
    dashboard_ready = (
        not hard_failed
        and not open_checks
        and release_state.get("status") == "RELEASE_STATE_READY"
        and governed_state.get("status") == "PASS"
    )
    blockers = [f"{check['name']}={check['status']}:{check['detail']}" for check in hard_failed + open_checks]
    if github_state.get("status") == "OPEN" and github_state.get("evidence"):
        blockers.append(f"github_governance={github_state.get('evidence')}")
    if include_github:
        for action in github_actions.get("next_actions", []):
            blockers.append(str(action))

    status = "RELEASE_DASHBOARD_READY" if dashboard_ready else "RELEASE_DASHBOARD_FAIL" if hard_failed else "RELEASE_DASHBOARD_OPEN"
    return {
        "status": status,
        "version": package_version(),
        "project_root": str(cfg.project_root),
        "current_state": release_state.get("current_state"),
        "head_sha": head_sha,
        "tags_at_head": git_payload.get("tags_at_head", []),
        "release_state_status": release_state.get("status"),
        "distribution_manifest_status": distribution_manifest.get("status"),
        "distribution_manifest": distribution_manifest,
        "governance_report_status": governance_report.get("status"),
        "governance_report": governance_report,
        "github_actions_status": github_actions.get("status"),
        "github_actions": github_actions,
        "remote_branch_status": remote_branch.get("status"),
        "hosted_governance_status": (
            "OPEN"
            if github_state.get("status") == "OPEN"
            else "PASS"
            if release_state.get("status") == "RELEASE_STATE_READY"
            else "UNVERIFIED"
        ),
        "current_head_receipts_summary": receipt_summary,
        "current_head_receipts": current_head_receipts,
        "checks": checks,
        "blockers": sorted(set(blockers)),
        "release_states": release_state.get("states", []),
        "next_commands": sorted(set(str(command) for command in release_state.get("next_commands", []))),
    }


def run_release_dashboard(args: argparse.Namespace, cfg: Settings) -> int:
    report = _cli.build_release_dashboard_report(
        cfg,
        include_github=args.include_github,
        github_workflow=args.github_workflow,
        probe_workflow=args.probe_workflow,
    )
    emit_payload(report, args.format)
    if report["status"] == "RELEASE_DASHBOARD_FAIL":
        return 2
    if args.strict and report["status"] != "RELEASE_DASHBOARD_READY":
        return 2
    return 0


def _hosted_step(
    step_id: str,
    status: str,
    evidence: str,
    command: str,
    owner: str = "operator",
) -> dict[str, str]:
    return {
        "step_id": step_id,
        "status": status,
        "owner": owner,
        "evidence": evidence,
        "command": command,
    }


def _check_status(checks: list[dict[str, Any]], name: str) -> str:
    for check in checks:
        if isinstance(check, dict) and check.get("name") == name:
            return str(check.get("status") or "UNVERIFIED")
    return "UNVERIFIED"


def _check_detail(checks: list[dict[str, Any]], name: str) -> str:
    for check in checks:
        if isinstance(check, dict) and check.get("name") == name:
            return str(check.get("detail") or "")
    return ""


def _open_if_not_pass(status: str) -> str:
    return "PASS" if status == "PASS" else "OPEN" if status in {"WARN", "FAIL", "UNVERIFIED"} else status


def build_release_hosted_governance_report(
    cfg: Settings,
    *,
    github_workflow: str = "CI",
    probe_workflow: str = "CI Startup Probe",
) -> dict[str, Any]:
    dashboard = _cli.build_release_dashboard_report(
        cfg,
        include_github=True,
        github_workflow=github_workflow,
        probe_workflow=probe_workflow,
    )
    github_actions = dashboard.get("github_actions", {})
    if not isinstance(github_actions, dict):
        github_actions = {}
    checks = [check for check in github_actions.get("checks", []) if isinstance(check, dict)]
    runs = github_actions.get("runs", {})
    if not isinstance(runs, dict):
        runs = {}
    support_summary = github_actions.get("support_summary", {})
    if not isinstance(support_summary, dict):
        support_summary = {}
    startup_blocker = github_actions.get("startup_blocker", {})
    if not isinstance(startup_blocker, dict):
        startup_blocker = {}
    billing = github_actions.get("billing", {})
    if not isinstance(billing, dict):
        billing = {}
    branch_protection = github_actions.get("branch_protection", {})
    if not isinstance(branch_protection, dict):
        branch_protection = {}

    head_sha = str(dashboard.get("head_sha") or "")
    support_bundle_path = cfg.project_root / SUPPORT_BUNDLE_DIR / f"support-bundle-{head_sha[:12]}.json" if head_sha else None
    support_bundle_status = "UNVERIFIED"
    support_bundle_evidence = "support bundle path unavailable"
    if support_bundle_path is not None:
        support_bundle_check = _cli.verify_release_support_bundle(cfg, support_bundle_path, require_current_head=True)
        support_bundle_status = "PASS" if support_bundle_check.get("status") == "SUPPORT_BUNDLE_VERIFIED" else "OPEN"
        support_bundle_evidence = f"{support_bundle_check.get('status')} {support_bundle_path}"

    actions_enabled_status = _check_status(checks, "actions_enabled")
    workflow_token_status = _check_status(checks, "workflow_token_permissions")
    ci_status = _check_status(checks, "latest_ci")
    probe_status = _check_status(checks, "startup_probe")
    check_suite_status = _check_status(checks, "github_actions_check_suites_before_runs")
    billing_status = _check_status(checks, "actions_billing")
    branch_protection_status = _check_status(checks, "branch_protection_api")
    current_head_startup_run_ids = support_summary.get("current_head_startup_run_ids", [])
    if not isinstance(current_head_startup_run_ids, list):
        current_head_startup_run_ids = []

    required_scope = billing.get("required_scope")
    billing_command = (
        f"gh auth refresh -h github.com -s {required_scope}"
        if required_scope
        else "Inspect GitHub Actions billing/minutes in account settings."
    )

    steps = [
        _hosted_step(
            "actions_repository_policy",
            _open_if_not_pass(actions_enabled_status),
            _check_detail(checks, "actions_enabled"),
            "Open GitHub repository Settings -> Actions -> General and confirm Actions is enabled for this repository.",
        ),
        _hosted_step(
            "workflow_token_policy",
            _open_if_not_pass(workflow_token_status),
            _check_detail(checks, "workflow_token_permissions"),
            "Open GitHub repository Settings -> Actions -> General and confirm workflow token permissions are acceptable.",
        ),
        _hosted_step(
            "ci_workflow_registration",
            _open_if_not_pass(_check_status(checks, f"workflow_registered:{github_workflow}")),
            _check_detail(checks, f"workflow_registered:{github_workflow}"),
            f"gh workflow view {github_workflow!r}",
        ),
        _hosted_step(
            "startup_probe_registration",
            _open_if_not_pass(_check_status(checks, f"workflow_registered:{probe_workflow}")),
            _check_detail(checks, f"workflow_registered:{probe_workflow}"),
            f"gh workflow view {probe_workflow!r}",
        ),
        _hosted_step(
            "ci_run_admission",
            _open_if_not_pass(ci_status),
            _check_detail(checks, "latest_ci"),
            f"gh run view {support_summary.get('ci_run_id') or '<ci_run_id>'} --json databaseId,name,status,conclusion,headSha,jobs,url",
        ),
        _hosted_step(
            "current_head_push_startup",
            "OPEN" if current_head_startup_run_ids else "PASS",
            f"run_ids={','.join(str(run_id) for run_id in current_head_startup_run_ids)}"
            if current_head_startup_run_ids
            else "no current-head push startup failures detected outside named workflow handles",
            f"gh run view {current_head_startup_run_ids[0]} --json databaseId,name,status,conclusion,headSha,jobs,url"
            if current_head_startup_run_ids
            else "gh run list --limit 10 --json databaseId,name,status,conclusion,headSha,url,event,createdAt",
        ),
        _hosted_step(
            "startup_probe_admission",
            _open_if_not_pass(probe_status),
            _check_detail(checks, "startup_probe"),
            f"gh run view {support_summary.get('startup_probe_run_id') or '<startup_probe_run_id>'} --json databaseId,name,status,conclusion,headSha,jobs,url",
        ),
        _hosted_step(
            "check_suite_admission",
            _open_if_not_pass(check_suite_status),
            _check_detail(checks, "github_actions_check_suites_before_runs"),
            f"gh api repos/{github_actions.get('repo') or '<owner/repo>'}/commits/{head_sha or '<head_sha>'}/check-suites",
        ),
        _hosted_step(
            "billing_visibility",
            _open_if_not_pass(billing_status),
            str(billing.get("error") or _check_detail(checks, "actions_billing")),
            billing_command,
        ),
        _hosted_step(
            "branch_protection",
            _open_if_not_pass(branch_protection_status),
            str(branch_protection.get("error") or _check_detail(checks, "branch_protection_api")),
            "Upgrade GitHub plan or make the repository public before enforcing private-repo branch protection.",
        ),
        _hosted_step(
            "support_bundle",
            support_bundle_status,
            support_bundle_evidence,
            "mucaro release support-bundle --save --format text",
        ),
    ]
    counts = {
        "pass": sum(1 for step in steps if step["status"] == "PASS"),
        "open": sum(1 for step in steps if step["status"] == "OPEN"),
        "blocked": sum(1 for step in steps if step["status"] == "BLOCKED"),
        "fail": sum(1 for step in steps if step["status"] == "FAIL"),
        "unverified": sum(1 for step in steps if step["status"] == "UNVERIFIED"),
        "total": len(steps),
    }
    hosted_ready = dashboard.get("hosted_governance_status") == "PASS" and github_actions.get("status") == "GITHUB_ACTIONS_DIAGNOSTIC_OK"
    status = "HOSTED_GOVERNANCE_READY" if hosted_ready and counts["pass"] == counts["total"] else "HOSTED_GOVERNANCE_OPEN"
    return {
        "status": status,
        "version": package_version(),
        "project_root": str(cfg.project_root),
        "head_sha": head_sha,
        "tag_at_head": dashboard.get("tags_at_head", []),
        "release_dashboard_status": dashboard.get("status"),
        "release_state_status": dashboard.get("release_state_status"),
        "hosted_governance_status": dashboard.get("hosted_governance_status"),
        "github_actions_status": github_actions.get("status"),
        "support_classification": support_summary.get("classification"),
        "ci_run_id": support_summary.get("ci_run_id"),
        "ci_run_url": support_summary.get("ci_run_url"),
        "startup_probe_run_id": support_summary.get("startup_probe_run_id"),
        "startup_probe_run_url": support_summary.get("startup_probe_run_url"),
        "current_head_startup_runs": support_summary.get("current_head_startup_runs", []),
        "current_head_startup_run_ids": support_summary.get("current_head_startup_run_ids", []),
        "ci_jobs_count": support_summary.get("ci_jobs_count"),
        "startup_probe_jobs_count": support_summary.get("startup_probe_jobs_count"),
        "actions_enabled": support_summary.get("actions_enabled"),
        "allowed_actions": support_summary.get("allowed_actions"),
        "default_workflow_permissions": support_summary.get("default_workflow_permissions"),
        "billing_available": billing.get("available"),
        "billing_required_scope": billing.get("required_scope"),
        "branch_protection_available": branch_protection.get("available"),
        "startup_blocker": startup_blocker,
        "counts": counts,
        "steps": steps,
        "support_bundle": {
            "path": str(support_bundle_path) if support_bundle_path is not None else None,
            "status": support_bundle_status,
            "evidence": support_bundle_evidence,
        },
        "next_actions": sorted(set(str(action) for action in [*github_actions.get("next_actions", []), *(step["command"] for step in steps if step["status"] != "PASS")])),
    }


def run_release_hosted_governance(args: argparse.Namespace, cfg: Settings) -> int:
    report = _cli.build_release_hosted_governance_report(
        cfg,
        github_workflow=args.github_workflow,
        probe_workflow=args.probe_workflow,
    )
    emit_payload(report, args.format)
    if report["status"] == "HOSTED_GOVERNANCE_READY":
        return 0
    return 2 if args.strict else 0


def _completion_requirement_by_id(audit: dict[str, Any], requirement_id: str) -> dict[str, Any]:
    for row in audit.get("requirements", []):
        if isinstance(row, dict) and row.get("requirement_id") == requirement_id:
            return row
    return {}


def _incident_packet_copy_lines(packet: dict[str, Any]) -> list[str]:
    lines = [
        "Mucaro AI hosted governance incident packet",
        f"head_sha={packet.get('head_sha')}",
        f"tag_at_head={_support_copy_value(packet.get('tag_at_head'))}",
        f"case_status={packet.get('case_status')}",
        f"hosted_governance_status={packet.get('hosted_governance_status')}",
        f"github_actions_status={packet.get('github_actions_status')}",
        f"support_classification={packet.get('support_classification')}",
        f"current_head_startup_run_ids={_support_copy_value(packet.get('current_head_startup_run_ids'))}",
        f"startup_blocker_causes={_support_copy_value(packet.get('startup_blocker_causes'))}",
        f"support_bundle_path={packet.get('support_bundle_path')}",
    ]
    for step in packet.get("open_steps", []):
        if isinstance(step, dict):
            lines.append(
                "open_step="
                f"{_support_copy_value(step.get('step_id'))} "
                f"status:{_support_copy_value(step.get('status'))} "
                f"evidence:{_support_copy_line_value(step.get('evidence'))} "
                f"command:{_support_copy_value(step.get('command'))}"
            )
    lines.extend(f"diagnostic_command={command}" for command in packet.get("diagnostic_commands", []))
    return lines


def build_release_incident_packet(
    cfg: Settings,
    *,
    github_workflow: str = "CI",
    probe_workflow: str = "CI Startup Probe",
    output_path: Path | None = None,
    save: bool = False,
) -> dict[str, Any]:
    hosted = _cli.build_release_hosted_governance_report(
        cfg,
        github_workflow=github_workflow,
        probe_workflow=probe_workflow,
    )
    completion = _cli.build_completion_audit_report(
        cfg,
        include_github=True,
        github_workflow=github_workflow,
        probe_workflow=probe_workflow,
    )
    support_bundle = hosted.get("support_bundle") if isinstance(hosted.get("support_bundle"), dict) else {}
    startup_blocker = hosted.get("startup_blocker") if isinstance(hosted.get("startup_blocker"), dict) else {}
    open_steps = [
        step
        for step in hosted.get("steps", [])
        if isinstance(step, dict) and step.get("status") != "PASS"
    ]
    diagnostic_commands = sorted(
        set(
            str(command)
            for command in [
                *hosted.get("next_actions", []),
                *(step.get("command") for step in open_steps if isinstance(step, dict)),
                "mucaro release hosted-governance --format text",
                "mucaro audit completion --include-github --format text",
                "mucaro certify github-actions --format text",
            ]
            if command
        )
    )
    hosted_requirement = _completion_requirement_by_id(completion, "hosted_governance")
    incident_open = hosted.get("status") != "HOSTED_GOVERNANCE_READY"
    checks = [
        _certification_gate("hosted_report_present", "PASS" if hosted.get("status") else "FAIL", str(hosted.get("status"))),
        _certification_gate("completion_audit_present", "PASS" if completion.get("status") else "FAIL", str(completion.get("status"))),
        _certification_gate("head_sha", "PASS" if _is_hex_sha(hosted.get("head_sha")) else "FAIL", str(hosted.get("head_sha"))),
        _certification_gate("open_steps", "PASS" if open_steps or not incident_open else "FAIL", f"count={len(open_steps)}"),
        _certification_gate("diagnostic_commands", "PASS" if diagnostic_commands else "FAIL", f"count={len(diagnostic_commands)}"),
    ]
    failed = [check for check in checks if check.get("status") == "FAIL"]
    packet = {
        "status": "HOSTED_INCIDENT_PACKET_FAILED"
        if failed
        else "HOSTED_INCIDENT_PACKET_READY"
        if incident_open
        else "HOSTED_INCIDENT_PACKET_NOT_REQUIRED",
        "version": package_version(),
        "project_root": str(cfg.project_root),
        "head_sha": hosted.get("head_sha"),
        "tag_at_head": hosted.get("tag_at_head", []),
        "case_status": hosted.get("status"),
        "hosted_governance_status": hosted.get("hosted_governance_status"),
        "github_actions_status": hosted.get("github_actions_status"),
        "support_classification": hosted.get("support_classification"),
        "current_head_startup_run_ids": hosted.get("current_head_startup_run_ids", []),
        "startup_blocker_status": startup_blocker.get("status"),
        "startup_blocker_causes": startup_blocker.get("suspected_causes", []),
        "support_bundle_path": support_bundle.get("path"),
        "support_bundle_status": support_bundle.get("status"),
        "completion_audit_status": completion.get("status"),
        "completion_hosted_governance": hosted_requirement,
        "open_steps": open_steps,
        "diagnostic_commands": diagnostic_commands,
        "hosted_governance": hosted,
        "completion_audit": {
            "status": completion.get("status"),
            "current_state": completion.get("current_state"),
            "readiness_percent": completion.get("readiness_percent"),
            "counts": completion.get("counts"),
            "hosted_governance": hosted_requirement,
        },
        "checks": checks,
    }
    packet["copy_lines"] = _incident_packet_copy_lines(packet)
    if save or output_path is not None:
        packet["export"] = write_release_incident_packet(cfg, packet, output_path=output_path)
    return packet


def write_release_incident_packet(
    cfg: Settings,
    packet: dict[str, Any],
    *,
    output_path: Path | None = None,
) -> dict[str, Any]:
    head_sha = str(packet.get("head_sha") or "unknown")
    path = output_path or cfg.project_root / HOSTED_INCIDENT_PACKET_DIR / f"incident-packet-{head_sha[:12]}.json"
    if not path.is_absolute():
        path = cfg.project_root / path
    path.parent.mkdir(parents=True, exist_ok=True)
    artifact = {
        "schema_version": HOSTED_INCIDENT_PACKET_SCHEMA_VERSION,
        "created_utc": _utc_now(),
        "packet": packet,
    }
    path.write_text(json.dumps(artifact, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {
        "path": str(path),
        "sha256": _sha256_file(path),
        "size_bytes": path.stat().st_size,
        "schema_version": HOSTED_INCIDENT_PACKET_SCHEMA_VERSION,
    }


def verify_release_incident_packet(
    cfg: Settings,
    artifact_path: Path,
    *,
    require_current_head: bool = False,
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    path = artifact_path if artifact_path.is_absolute() else cfg.project_root / artifact_path
    checks: list[dict[str, str]] = []
    artifact: dict[str, Any] | None = None
    artifact_sha256: str | None = None
    artifact_size_bytes: int | None = None

    if path.exists() and path.is_file():
        checks.append(_certification_gate("artifact_exists", "PASS", str(path)))
        artifact_sha256 = _sha256_file(path)
        artifact_size_bytes = path.stat().st_size
        checks.append(_certification_gate("artifact_sha256", "PASS", artifact_sha256))
        if expected_sha256:
            expected = expected_sha256.strip().lower()
            checks.append(
                _certification_gate(
                    "expected_sha256",
                    "PASS" if artifact_sha256 == expected else "FAIL",
                    f"expected={expected} actual={artifact_sha256}",
                )
            )
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            loaded = None
            checks.append(_certification_gate("artifact_json", "FAIL", str(exc)))
        if isinstance(loaded, dict):
            artifact = loaded
            checks.append(_certification_gate("artifact_json", "PASS", "valid JSON object"))
        elif loaded is not None:
            checks.append(_certification_gate("artifact_json", "FAIL", "top-level JSON value is not an object"))
    else:
        checks.append(_certification_gate("artifact_exists", "FAIL", str(path)))

    packet: dict[str, Any] | None = None
    head_sha: str | None = None
    case_status: str | None = None
    hosted_governance_status: str | None = None
    support_classification: str | None = None
    current_head_startup_run_ids: list[Any] = []
    if artifact is not None:
        schema_version = artifact.get("schema_version")
        checks.append(
            _certification_gate(
                "schema_version",
                "PASS" if schema_version == HOSTED_INCIDENT_PACKET_SCHEMA_VERSION else "FAIL",
                str(schema_version),
            )
        )
        created_ok, created_detail = _parse_utc_timestamp(artifact.get("created_utc"))
        checks.append(_certification_gate("created_utc", "PASS" if created_ok else "FAIL", created_detail))
        raw_packet = artifact.get("packet")
        if isinstance(raw_packet, dict):
            packet = raw_packet
            checks.append(_certification_gate("packet_payload", "PASS", "packet object present"))
        else:
            checks.append(_certification_gate("packet_payload", "FAIL", "packet object missing"))

    if packet is not None:
        raw_head_sha = packet.get("head_sha")
        if _is_hex_sha(raw_head_sha):
            head_sha = str(raw_head_sha)
            checks.append(_certification_gate("packet_head_sha", "PASS", head_sha))
        else:
            checks.append(_certification_gate("packet_head_sha", "FAIL", str(raw_head_sha)))
        packet_status = str(packet.get("status") or "")
        checks.append(
            _certification_gate(
                "packet_status",
                "PASS" if packet_status in {"HOSTED_INCIDENT_PACKET_READY", "HOSTED_INCIDENT_PACKET_NOT_REQUIRED"} else "FAIL",
                packet_status,
            )
        )
        copy_lines = packet.get("copy_lines")
        checks.append(
            _certification_gate(
                "copy_lines",
                "PASS" if isinstance(copy_lines, list) and copy_lines else "FAIL",
                "present" if isinstance(copy_lines, list) and copy_lines else "missing",
            )
        )
        diagnostic_commands = packet.get("diagnostic_commands")
        checks.append(
            _certification_gate(
                "diagnostic_commands",
                "PASS" if isinstance(diagnostic_commands, list) and diagnostic_commands else "FAIL",
                "present" if isinstance(diagnostic_commands, list) and diagnostic_commands else "missing",
            )
        )
        case_status = str(packet.get("case_status") or "")
        hosted_governance_status = str(packet.get("hosted_governance_status") or "")
        support_classification = str(packet.get("support_classification") or "")
        startup_ids = packet.get("current_head_startup_run_ids", [])
        current_head_startup_run_ids = startup_ids if isinstance(startup_ids, list) else []

    current_head: str | None = None
    if require_current_head:
        head_ok, current_head_output = _cli._git_output(cfg, ["rev-parse", "HEAD"])
        current_head = current_head_output if head_ok else None
        checks.append(
            _certification_gate(
                "current_head_binding",
                "PASS" if head_ok and head_sha == current_head_output else "FAIL",
                f"packet_head={head_sha} current_head={current_head_output if head_ok else current_head_output or 'unavailable'}",
            )
        )

    failed = [check for check in checks if check["status"] == "FAIL"]
    return {
        "status": "HOSTED_INCIDENT_PACKET_VERIFIED" if not failed else "HOSTED_INCIDENT_PACKET_VERIFY_FAILED",
        "project_root": str(cfg.project_root),
        "artifact_path": str(path),
        "artifact": {
            "path": str(path),
            "sha256": artifact_sha256,
            "size_bytes": artifact_size_bytes,
            "schema_version": artifact.get("schema_version") if artifact else None,
            "created_utc": artifact.get("created_utc") if artifact else None,
        },
        "head_sha": head_sha,
        "current_head": current_head,
        "case_status": case_status,
        "hosted_governance_status": hosted_governance_status,
        "support_classification": support_classification,
        "current_head_startup_run_ids": current_head_startup_run_ids,
        "copy_lines": packet.get("copy_lines", []) if packet else [],
        "diagnostic_commands": packet.get("diagnostic_commands", []) if packet else [],
        "checks": checks,
    }


def run_release_incident_packet(args: argparse.Namespace, cfg: Settings) -> int:
    if args.verify:
        report = verify_release_incident_packet(
            cfg,
            args.verify,
            require_current_head=args.require_current_head,
            expected_sha256=args.expected_sha256,
        )
        emit_payload(report, args.format)
        return 0 if report["status"] == "HOSTED_INCIDENT_PACKET_VERIFIED" else 2
    if args.require_current_head or args.expected_sha256:
        raise MucaroCLIError("ERROR_HOSTED_INCIDENT_PACKET_VERIFY_OPTION", "--require-current-head and --expected-sha256 require --verify")
    report = build_release_incident_packet(
        cfg,
        github_workflow=args.github_workflow,
        probe_workflow=args.probe_workflow,
        output_path=args.output,
        save=args.save or args.output is not None,
    )
    emit_payload(report, args.format)
    if report["status"] == "HOSTED_INCIDENT_PACKET_FAILED":
        return 2
    return 0


def _release_next_action_from_step(step: dict[str, Any]) -> dict[str, Any]:
    step_id = str(step.get("step_id") or "unknown_step")
    return {
        "action_id": step_id,
        "priority": _NEXT_ACTION_PRIORITIES.get(step_id, 999),
        "status": str(step.get("status") or "UNVERIFIED"),
        "owner": str(step.get("owner") or "operator"),
        "reason": _NEXT_ACTION_REASONS.get(step_id, "This hosted governance step is not yet passing."),
        "evidence": str(step.get("evidence") or ""),
        "command": str(step.get("command") or ""),
    }


def _support_copy_value(value: Any) -> str:
    if isinstance(value, list):
        return ",".join(str(item) for item in value)
    if value is None:
        return ""
    return str(value)


def _support_copy_line_value(value: Any) -> str:
    return _support_copy_value(value).replace("\n", "\\n")


def _compact_id_list(values: Any) -> str:
    if not isinstance(values, list):
        return ""
    return ",".join(str(value) for value in values if value is not None)


def _build_release_next_actions_support_copy(runbook: dict[str, Any]) -> dict[str, Any]:
    summary_keys = [
        "head_sha",
        "tag_at_head",
        "release_dashboard_status",
        "release_state_status",
        "github_actions_status",
        "hosted_governance_status",
        "support_classification",
    ]
    run_handle_keys = [
        "ci_run_id",
        "ci_run_url",
        "ci_jobs_count",
        "startup_probe_run_id",
        "startup_probe_run_url",
        "startup_probe_jobs_count",
        "current_head_startup_run_ids",
    ]
    summary = {key: runbook.get(key) for key in summary_keys}
    run_handles = {key: runbook.get(key) for key in run_handle_keys}
    artifact_paths = runbook.get("artifact_paths") if isinstance(runbook.get("artifact_paths"), dict) else {}
    verification_commands = [
        str(command)
        for command in runbook.get("verification_commands", [])
        if command
    ]
    open_actions = [
        {
            "priority": action.get("priority"),
            "action_id": action.get("action_id"),
            "status": action.get("status"),
            "owner": action.get("owner"),
            "command": action.get("command"),
            "evidence": action.get("evidence"),
        }
        for action in runbook.get("actions", [])
        if isinstance(action, dict)
    ]

    copy_lines = ["Mucaro AI release governance handoff"]
    copy_lines.extend(f"{key}={_support_copy_value(summary[key])}" for key in summary_keys)
    copy_lines.extend(f"{key}={_support_copy_value(run_handles[key])}" for key in run_handle_keys)
    for artifact_id in ["distribution_manifest", "governance_report", "support_bundle"]:
        copy_lines.append(f"artifact_{artifact_id}={_support_copy_value(artifact_paths.get(artifact_id))}")
    copy_lines.extend(f"verify_command={command}" for command in verification_commands)
    copy_lines.extend(
        "open_action="
        f"priority:{_support_copy_value(action.get('priority'))} "
        f"action:{_support_copy_value(action.get('action_id'))} "
        f"status:{_support_copy_value(action.get('status'))} "
        f"owner:{_support_copy_value(action.get('owner'))} "
        f"command:{_support_copy_value(action.get('command'))} "
        f"evidence:{_support_copy_line_value(action.get('evidence'))}"
        for action in open_actions
    )
    return {
        "title": "Mucaro AI release governance handoff",
        "summary": summary,
        "run_handles": run_handles,
        "artifact_paths": artifact_paths,
        "verification_commands": verification_commands,
        "open_actions": open_actions,
        "copy_lines": copy_lines,
    }


def build_release_next_actions_report(
    cfg: Settings,
    *,
    github_workflow: str = "CI",
    probe_workflow: str = "CI Startup Probe",
) -> dict[str, Any]:
    hosted = _cli.build_release_hosted_governance_report(
        cfg,
        github_workflow=github_workflow,
        probe_workflow=probe_workflow,
    )
    head_sha = str(hosted.get("head_sha") or "")
    head_prefix = head_sha[:12]
    artifact_paths = {
        "distribution_manifest": str(cfg.project_root / DISTRIBUTION_MANIFEST_DIR / f"distribution-manifest-{head_prefix}.json")
        if head_prefix
        else None,
        "governance_report": str(cfg.project_root / GOVERNANCE_REPORT_DIR / f"governance-report-{head_prefix}.json")
        if head_prefix
        else None,
        "support_bundle": hosted.get("support_bundle", {}).get("path")
        if isinstance(hosted.get("support_bundle"), dict)
        else None,
    }
    verification_commands = [
        "mucaro release receipts --current-head --format text",
        "mucaro release dashboard --include-github --format text",
        "mucaro release hosted-governance --format text",
        "mucaro audit completion --include-github --format text",
    ]
    if artifact_paths["distribution_manifest"]:
        verification_commands.append(
            f"mucaro package distribution-manifest --verify {artifact_paths['distribution_manifest']} "
            "--require-current-head --format text"
        )
    if artifact_paths["governance_report"]:
        verification_commands.append(
            f"mucaro release governance-report --verify {artifact_paths['governance_report']} "
            "--require-current-head --format text"
        )
    if artifact_paths["support_bundle"]:
        verification_commands.append(
            f"mucaro release support-bundle --verify {artifact_paths['support_bundle']} "
            "--require-current-head --format text"
        )

    actions = [
        _release_next_action_from_step(step)
        for step in hosted.get("steps", [])
        if isinstance(step, dict) and step.get("status") != "PASS"
    ]
    if hosted.get("release_dashboard_status") == "RELEASE_DASHBOARD_FAIL":
        actions.append(
            {
                "action_id": "local_release_evidence",
                "priority": _NEXT_ACTION_PRIORITIES["local_release_evidence"],
                "status": "OPEN",
                "owner": "operator",
                "reason": _NEXT_ACTION_REASONS["local_release_evidence"],
                "evidence": "release_dashboard_status=RELEASE_DASHBOARD_FAIL",
                "command": "mucaro release dashboard --include-github --format text",
            }
        )
    actions.sort(key=lambda action: (int(action["priority"]), str(action["action_id"])))
    counts = {
        "open": len(actions),
        "total": len(actions),
    }
    status = (
        "RELEASE_NEXT_ACTIONS_READY"
        if hosted.get("status") == "HOSTED_GOVERNANCE_READY" and not actions
        else "RELEASE_NEXT_ACTIONS_OPEN"
    )
    report = {
        "status": status,
        "version": package_version(),
        "project_root": str(cfg.project_root),
        "head_sha": head_sha,
        "tag_at_head": hosted.get("tag_at_head", []),
        "hosted_governance_status": hosted.get("hosted_governance_status"),
        "release_dashboard_status": hosted.get("release_dashboard_status"),
        "release_state_status": hosted.get("release_state_status"),
        "github_actions_status": hosted.get("github_actions_status"),
        "support_classification": hosted.get("support_classification"),
        "ci_run_id": hosted.get("ci_run_id"),
        "ci_run_url": hosted.get("ci_run_url"),
        "startup_probe_run_id": hosted.get("startup_probe_run_id"),
        "startup_probe_run_url": hosted.get("startup_probe_run_url"),
        "current_head_startup_runs": hosted.get("current_head_startup_runs", []),
        "current_head_startup_run_ids": hosted.get("current_head_startup_run_ids", []),
        "ci_jobs_count": hosted.get("ci_jobs_count"),
        "startup_probe_jobs_count": hosted.get("startup_probe_jobs_count"),
        "artifact_paths": artifact_paths,
        "verification_commands": verification_commands,
        "actions": actions,
        "counts": counts,
    }
    report["support_copy"] = _build_release_next_actions_support_copy(report)
    return report


def write_release_next_actions_report(
    cfg: Settings,
    report: dict[str, Any],
    *,
    output_path: Path | None = None,
) -> dict[str, Any]:
    head_sha = str(report.get("head_sha") or "unknown")
    path = output_path or cfg.project_root / NEXT_ACTIONS_DIR / f"next-actions-{head_sha[:12]}.json"
    if not path.is_absolute():
        path = cfg.project_root / path
    path.parent.mkdir(parents=True, exist_ok=True)
    artifact = {
        "schema_version": NEXT_ACTIONS_SCHEMA_VERSION,
        "created_utc": _utc_now(),
        "runbook": report,
    }
    path.write_text(json.dumps(artifact, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return {
        "path": str(path),
        "sha256": _sha256_file(path),
        "size_bytes": path.stat().st_size,
        "schema_version": NEXT_ACTIONS_SCHEMA_VERSION,
    }


def verify_release_next_actions_report(
    cfg: Settings,
    artifact_path: Path,
    *,
    require_current_head: bool = False,
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    path = artifact_path if artifact_path.is_absolute() else cfg.project_root / artifact_path
    checks: list[dict[str, str]] = []
    artifact: dict[str, Any] | None = None
    artifact_sha256: str | None = None
    artifact_size_bytes: int | None = None

    if path.exists() and path.is_file():
        checks.append(_certification_gate("artifact_exists", "PASS", str(path)))
        artifact_sha256 = _sha256_file(path)
        artifact_size_bytes = path.stat().st_size
        checks.append(_certification_gate("artifact_sha256", "PASS", artifact_sha256))
        if expected_sha256:
            expected = expected_sha256.strip().lower()
            checks.append(
                _certification_gate(
                    "expected_sha256",
                    "PASS" if artifact_sha256 == expected else "FAIL",
                    f"expected={expected} actual={artifact_sha256}",
                )
            )
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            loaded = None
            checks.append(_certification_gate("artifact_json", "FAIL", str(exc)))
        if isinstance(loaded, dict):
            artifact = loaded
            checks.append(_certification_gate("artifact_json", "PASS", "valid JSON object"))
        elif loaded is not None:
            checks.append(_certification_gate("artifact_json", "FAIL", "top-level JSON value is not an object"))
    else:
        checks.append(_certification_gate("artifact_exists", "FAIL", str(path)))

    runbook: dict[str, Any] | None = None
    if artifact is not None:
        schema_version = artifact.get("schema_version")
        checks.append(
            _certification_gate(
                "schema_version",
                "PASS" if schema_version == NEXT_ACTIONS_SCHEMA_VERSION else "FAIL",
                str(schema_version),
            )
        )
        created_ok, created_detail = _parse_utc_timestamp(artifact.get("created_utc"))
        checks.append(_certification_gate("created_utc", "PASS" if created_ok else "FAIL", created_detail))
        raw_runbook = artifact.get("runbook")
        if isinstance(raw_runbook, dict):
            runbook = raw_runbook
            checks.append(_certification_gate("runbook_payload", "PASS", "runbook object present"))
        else:
            checks.append(_certification_gate("runbook_payload", "FAIL", "runbook object missing"))

    head_sha: str | None = None
    runbook_status: str | None = None
    if runbook is not None:
        raw_head_sha = runbook.get("head_sha")
        if _is_hex_sha(raw_head_sha):
            head_sha = str(raw_head_sha)
            checks.append(_certification_gate("runbook_head_sha", "PASS", head_sha))
        else:
            checks.append(_certification_gate("runbook_head_sha", "FAIL", str(raw_head_sha)))
        runbook_status = str(runbook.get("status") or "")
        checks.append(
            _certification_gate(
                "runbook_status",
                "PASS" if runbook_status in {"RELEASE_NEXT_ACTIONS_OPEN", "RELEASE_NEXT_ACTIONS_READY"} else "FAIL",
                runbook_status,
            )
        )
        checks.append(
            _certification_gate(
                "actions_payload",
                "PASS" if isinstance(runbook.get("actions"), list) else "FAIL",
                "present" if isinstance(runbook.get("actions"), list) else "missing",
            )
        )
        checks.append(
            _certification_gate(
                "verification_commands",
                "PASS" if isinstance(runbook.get("verification_commands"), list) else "FAIL",
                "present" if isinstance(runbook.get("verification_commands"), list) else "missing",
            )
        )
        checks.append(
            _certification_gate(
                "counts_payload",
                "PASS" if isinstance(runbook.get("counts"), dict) else "FAIL",
                "present" if isinstance(runbook.get("counts"), dict) else "missing",
            )
        )
        support_copy = runbook.get("support_copy")
        checks.append(
            _certification_gate(
                "support_copy_payload",
                "PASS" if isinstance(support_copy, dict) else "FAIL",
                "present" if isinstance(support_copy, dict) else "missing",
            )
        )
        support_copy_lines = support_copy.get("copy_lines") if isinstance(support_copy, dict) else None
        checks.append(
            _certification_gate(
                "support_copy_lines",
                "PASS" if isinstance(support_copy_lines, list) and support_copy_lines else "FAIL",
                "present" if isinstance(support_copy_lines, list) and support_copy_lines else "missing",
            )
        )

    current_head: str | None = None
    if require_current_head:
        head_ok, current_head_output = _cli._git_output(cfg, ["rev-parse", "HEAD"])
        current_head = current_head_output if head_ok else None
        checks.append(
            _certification_gate(
                "current_head_binding",
                "PASS" if head_ok and head_sha == current_head_output else "FAIL",
                f"runbook_head={head_sha} current_head={current_head_output if head_ok else current_head_output or 'unavailable'}",
            )
        )

    failed = [check for check in checks if check["status"] == "FAIL"]
    return {
        "status": "RELEASE_NEXT_ACTIONS_VERIFIED" if not failed else "RELEASE_NEXT_ACTIONS_VERIFY_FAILED",
        "project_root": str(cfg.project_root),
        "artifact": {
            "path": str(path),
            "sha256": artifact_sha256,
            "size_bytes": artifact_size_bytes,
            "schema_version": artifact.get("schema_version") if artifact else None,
            "created_utc": artifact.get("created_utc") if artifact else None,
        },
        "head_sha": head_sha,
        "current_head": current_head,
        "runbook_status": runbook_status,
        "checks": checks,
    }


def run_release_next_actions(args: argparse.Namespace, cfg: Settings) -> int:
    if args.verify:
        report = _cli.verify_release_next_actions_report(
            cfg,
            args.verify,
            require_current_head=args.require_current_head,
            expected_sha256=args.expected_sha256,
        )
        emit_payload(report, args.format)
        return 0 if report["status"] == "RELEASE_NEXT_ACTIONS_VERIFIED" else 2
    if args.require_current_head or args.expected_sha256:
        raise MucaroCLIError("ERROR_RELEASE_NEXT_ACTIONS_VERIFY_OPTION", "--require-current-head and --expected-sha256 require --verify")
    report = _cli.build_release_next_actions_report(
        cfg,
        github_workflow=args.github_workflow,
        probe_workflow=args.probe_workflow,
    )
    if args.save or args.output:
        report["export"] = _cli.write_release_next_actions_report(cfg, report, output_path=args.output)
    emit_payload(report, args.format)
    if report["status"] == "RELEASE_NEXT_ACTIONS_READY":
        return 0
    return 2 if args.strict else 0


def _artifact_export(payload: dict[str, Any]) -> dict[str, Any]:
    export = payload.get("export")
    if isinstance(export, dict):
        return {
            "path": export.get("path"),
            "sha256": export.get("sha256"),
            "size_bytes": export.get("size_bytes"),
            "schema_version": export.get("schema_version"),
        }
    artifact = payload.get("artifact")
    if isinstance(artifact, dict):
        return {
            "path": artifact.get("path"),
            "sha256": artifact.get("sha256"),
            "size_bytes": artifact.get("size_bytes"),
            "schema_version": artifact.get("schema_version"),
        }
    return {"path": None, "sha256": None, "size_bytes": None, "schema_version": None}


def _selected_release_handoff_refresh_steps(refresh_steps: Sequence[str] | None = None) -> list[str]:
    selected = set(refresh_steps or RELEASE_HANDOFF_REFRESH_STEPS)
    return [step for step in RELEASE_HANDOFF_REFRESH_STEPS if step in selected]


def _release_handoff_slowest_steps(steps: list[dict[str, Any]], *, limit: int = 3) -> list[dict[str, Any]]:
    timed_steps = [
        step
        for step in steps
        if isinstance(step.get("elapsed_seconds"), int | float)
    ]
    ordered = sorted(timed_steps, key=lambda step: float(step["elapsed_seconds"]), reverse=True)
    return [
        {
            "step_id": step.get("step_id"),
            "status": step.get("status"),
            "elapsed_seconds": step.get("elapsed_seconds"),
            "detail": step.get("detail"),
        }
        for step in ordered[:limit]
    ]


def write_release_handoff_refresh_log(
    cfg: Settings,
    refresh: dict[str, Any],
    head_sha: str,
) -> dict[str, Any]:
    created = datetime.now(UTC)
    created_utc = created.isoformat().replace("+00:00", "Z")
    payload = {
        "schema_version": RELEASE_REFRESH_LOG_SCHEMA_VERSION,
        "created_utc": created_utc,
        "head_sha": head_sha,
        "refresh": refresh,
    }
    stamp = created.strftime("%Y%m%dT%H%M%S%fZ")
    path = cfg.project_root / RELEASE_REFRESH_LOG_DIR / f"refresh-{head_sha[:12]}-{stamp}.json"
    counter = 1
    while path.exists():
        path = cfg.project_root / RELEASE_REFRESH_LOG_DIR / f"refresh-{head_sha[:12]}-{stamp}-{counter}.json"
        counter += 1
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    path.write_bytes(encoded)
    return {
        "path": str(path),
        "sha256": hashlib.sha256(encoded).hexdigest(),
        "size_bytes": len(encoded),
        "schema_version": RELEASE_REFRESH_LOG_SCHEMA_VERSION,
    }


def run_release_handoff_certification_refresh(
    cfg: Settings,
    head_sha: str,
    *,
    refresh_steps: Sequence[str] | None = None,
    timeout_seconds: int = 0,
) -> dict[str, Any]:
    refresh_started_utc = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    refresh_started = time.monotonic()
    head_prefix = head_sha[:12]
    source_manifest = (
        cfg.project_root
        / "data"
        / "exports"
        / "packages"
        / f"mucaro-ai-{package_version()}-{head_prefix}-artifact-manifest.json"
    )
    commands = {
        "local_release": [sys.executable, "scripts/certify_release.py"],
        "python_dist": [sys.executable, "scripts/certify_python_distribution.py"],
        "source_artifact": [sys.executable, "scripts/certify_source_artifact.py", str(source_manifest)],
        "fresh_clone": [sys.executable, "scripts/certify_fresh_clone.py", "--ref", head_sha],
    }
    requested_steps = _selected_release_handoff_refresh_steps(refresh_steps)
    steps = []
    for step_id in requested_steps:
        step = _cli._release_handoff_certification_command(
            step_id,
            commands[step_id],
            cfg,
            timeout_seconds=timeout_seconds,
        )
        steps.append(step)
        if step.get("status") != "PASS":
            break
    failed = [step for step in steps if step.get("status") != "PASS"]
    refresh_ended_utc = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    total_elapsed_seconds = round(max(0.0, time.monotonic() - refresh_started), 3)
    refresh = {
        "requested": True,
        "status": "CERTIFICATION_REFRESH_FAILED" if failed else "CERTIFICATION_REFRESH_OK",
        "requested_steps": requested_steps,
        "timeout_seconds": timeout_seconds,
        "started_utc": refresh_started_utc,
        "ended_utc": refresh_ended_utc,
        "total_elapsed_seconds": total_elapsed_seconds,
        "slowest_steps": _release_handoff_slowest_steps(steps),
        "steps": steps,
    }
    refresh["log"] = write_release_handoff_refresh_log(cfg, refresh, head_sha)
    return refresh


def build_release_handoff_report(
    cfg: Settings,
    *,
    github_workflow: str = "CI",
    probe_workflow: str = "CI Startup Probe",
    refresh_certification: bool = False,
    refresh_steps: Sequence[str] | None = None,
    refresh_timeout_seconds: int = 0,
) -> dict[str, Any]:
    head_ok, head_sha = _cli._git_output(cfg, ["rev-parse", "HEAD"])
    head_sha = head_sha if head_ok and _is_hex_sha(head_sha) else ""
    dirty_ok, dirty_output = _cli._git_output(cfg, ["status", "--short"])
    worktree_clean = dirty_ok and not dirty_output.strip()
    receipts = _cli.list_release_receipts(cfg.project_root)
    current_head_receipts = [row for row in receipts if row.get("head_sha") == head_sha]
    receipt_summary = summarize_release_receipts(current_head_receipts)
    preflight_checks = [
        _certification_gate("current_head", "PASS" if head_sha else "FAIL", head_sha or "unavailable"),
        _certification_gate(
            "worktree_clean",
            "PASS" if worktree_clean else "FAIL",
            "clean" if worktree_clean else dirty_output or "unavailable",
        ),
    ]
    if any(check.get("status") == "FAIL" for check in preflight_checks):
        return {
            "status": "RELEASE_HANDOFF_FAILED",
            "version": package_version(),
            "project_root": str(cfg.project_root),
            "head_sha": head_sha or None,
            "tag_at_head": [],
            "hosted_governance_status": "UNVERIFIED",
            "release_dashboard_status": "UNVERIFIED",
            "release_state_status": "UNVERIFIED",
            "github_actions_status": "UNVERIFIED",
            "current_head_receipts_summary": receipt_summary,
            "certification_refresh": {
                "requested": refresh_certification,
                "status": "SKIPPED",
                "requested_steps": _selected_release_handoff_refresh_steps(refresh_steps) if refresh_certification else [],
                "timeout_seconds": refresh_timeout_seconds,
                "steps": [],
            },
            "artifacts": {},
            "artifact_verification": {},
            "checks": preflight_checks,
            "counts": {
                "pass": sum(1 for check in preflight_checks if check.get("status") == "PASS"),
                "open": 0,
                "fail": sum(1 for check in preflight_checks if check.get("status") == "FAIL"),
                "total": len(preflight_checks),
            },
            "verification_commands": [
                "git status --short",
                "mucaro release receipts --current-head --format text",
            ],
        }

    certification_refresh = (
        run_release_handoff_certification_refresh(
            cfg,
            head_sha,
            refresh_steps=refresh_steps,
            timeout_seconds=refresh_timeout_seconds,
        )
        if refresh_certification
        else {
            "requested": False,
            "status": "SKIPPED",
            "requested_steps": [],
            "timeout_seconds": refresh_timeout_seconds,
            "steps": [],
        }
    )
    refresh_checks = [
        _certification_gate(
            f"certification_refresh:{step.get('step_id')}",
            str(step.get("status")),
            str(step.get("detail") or ""),
        )
        for step in certification_refresh.get("steps", [])
        if isinstance(step, dict)
    ]
    if any(check.get("status") == "FAIL" for check in refresh_checks):
        checks = [*preflight_checks, *refresh_checks]
        return {
            "status": "RELEASE_HANDOFF_FAILED",
            "version": package_version(),
            "project_root": str(cfg.project_root),
            "head_sha": head_sha or None,
            "tag_at_head": [],
            "hosted_governance_status": "UNVERIFIED",
            "release_dashboard_status": "UNVERIFIED",
            "release_state_status": "UNVERIFIED",
            "github_actions_status": "UNVERIFIED",
            "current_head_receipts_summary": receipt_summary,
            "certification_refresh": certification_refresh,
            "artifacts": {},
            "artifact_verification": {},
            "checks": checks,
            "counts": {
                "pass": sum(1 for check in checks if check.get("status") == "PASS"),
                "open": 0,
                "fail": sum(1 for check in checks if check.get("status") == "FAIL"),
                "total": len(checks),
            },
            "verification_commands": [
                "mucaro release handoff --refresh-certification --format text",
                "mucaro release receipts --current-head --format text",
            ],
        }

    if refresh_certification:
        receipts = _cli.list_release_receipts(cfg.project_root)
        current_head_receipts = [row for row in receipts if row.get("head_sha") == head_sha]
        receipt_summary = summarize_release_receipts(current_head_receipts)

    distribution = _cli.build_distribution_manifest(cfg.project_root, save=True)
    distribution_export = _artifact_export(distribution)
    distribution_verify = _cli.verify_distribution_manifest(
        Path(str(distribution_export["path"])),
        root=cfg.project_root,
        expected_sha256=str(distribution_export["sha256"]),
        require_current_head=True,
    )

    support_bundle = _cli.build_release_support_bundle(
        cfg,
        github_workflow=github_workflow,
        probe_workflow=probe_workflow,
        save=True,
    )
    support_export = _artifact_export(support_bundle)
    support_verify = _cli.verify_release_support_bundle(
        cfg,
        Path(str(support_export["path"])),
        expected_sha256=str(support_export["sha256"]),
        require_current_head=True,
    )

    governance_report = support_bundle.get("governance_report")
    governance_path = (
        Path(str(governance_report.get("path")))
        if isinstance(governance_report, dict) and governance_report.get("path")
        else cfg.project_root / GOVERNANCE_REPORT_DIR / f"governance-report-{head_sha[:12]}.json"
    )
    governance_verify = _cli.verify_release_governance_report(cfg, governance_path, require_current_head=True)
    governance_export = _artifact_export(governance_verify)

    next_actions = _cli.build_release_next_actions_report(
        cfg,
        github_workflow=github_workflow,
        probe_workflow=probe_workflow,
    )
    next_actions_export = _cli.write_release_next_actions_report(cfg, next_actions)
    next_actions_verify = _cli.verify_release_next_actions_report(
        cfg,
        Path(str(next_actions_export["path"])),
        expected_sha256=str(next_actions_export["sha256"]),
        require_current_head=True,
    )

    expected_receipt_count = len(REQUIRED_DISTRIBUTION_RECEIPTS)
    checks = [
        *preflight_checks,
        *refresh_checks,
        _certification_gate(
            "current_head_receipts",
            (
                "PASS"
                if receipt_summary.get("total") == expected_receipt_count
                and receipt_summary.get("valid") == expected_receipt_count
                else "FAIL"
            ),
            f"total={receipt_summary.get('total')} valid={receipt_summary.get('valid')} invalid={receipt_summary.get('invalid')}",
        ),
        _certification_gate(
            "distribution_manifest",
            "PASS" if distribution_verify.get("status") == "DISTRIBUTION_MANIFEST_VERIFIED" else "FAIL",
            str(distribution_verify.get("status")),
        ),
        _certification_gate(
            "governance_report",
            "PASS" if governance_verify.get("status") == "GOVERNANCE_REPORT_VERIFIED" else "FAIL",
            str(governance_verify.get("status")),
        ),
        _certification_gate(
            "support_bundle",
            "PASS" if support_verify.get("status") == "SUPPORT_BUNDLE_VERIFIED" else "FAIL",
            str(support_verify.get("status")),
        ),
        _certification_gate(
            "next_actions",
            "PASS" if next_actions_verify.get("status") == "RELEASE_NEXT_ACTIONS_VERIFIED" else "FAIL",
            str(next_actions_verify.get("status")),
        ),
    ]
    hosted_status = str(next_actions.get("hosted_governance_status") or support_bundle.get("case_status") or "UNVERIFIED")
    if hosted_status != "PASS":
        checks.append(_certification_gate("hosted_governance", "OPEN", hosted_status))

    failed = [check for check in checks if check.get("status") == "FAIL"]
    open_checks = [check for check in checks if check.get("status") in {"OPEN", "WARN", "UNVERIFIED"}]
    status = "RELEASE_HANDOFF_FAILED" if failed else "RELEASE_HANDOFF_OPEN" if open_checks else "RELEASE_HANDOFF_READY"
    artifacts = {
        "distribution_manifest": distribution_export,
        "governance_report": governance_export,
        "support_bundle": support_export,
        "next_actions": next_actions_export,
    }
    verification_commands = [
        "mucaro release receipts --current-head --format text",
        "mucaro release dashboard --include-github --format text",
        "mucaro release hosted-governance --format text",
        "mucaro audit completion --include-github --format text",
        f"mucaro package distribution-manifest --verify {artifacts['distribution_manifest']['path']} "
        f"--expected-sha256 {artifacts['distribution_manifest']['sha256']} --require-current-head --format text",
        f"mucaro release governance-report --verify {artifacts['governance_report']['path']} "
        "--require-current-head --format text",
        f"mucaro release support-bundle --verify {artifacts['support_bundle']['path']} "
        f"--expected-sha256 {artifacts['support_bundle']['sha256']} --require-current-head --format text",
        f"mucaro release next-actions --verify {artifacts['next_actions']['path']} "
        f"--expected-sha256 {artifacts['next_actions']['sha256']} --require-current-head --format text",
    ]
    return {
        "status": status,
        "version": package_version(),
        "project_root": str(cfg.project_root),
        "head_sha": head_sha or None,
        "tag_at_head": next_actions.get("tag_at_head", []),
        "hosted_governance_status": next_actions.get("hosted_governance_status"),
        "release_dashboard_status": next_actions.get("release_dashboard_status"),
        "release_state_status": next_actions.get("release_state_status"),
        "github_actions_status": next_actions.get("github_actions_status"),
        "current_head_receipts_summary": receipt_summary,
        "certification_refresh": certification_refresh,
        "artifacts": artifacts,
        "artifact_verification": {
            "distribution_manifest": distribution_verify,
            "governance_report": governance_verify,
            "support_bundle": support_verify,
            "next_actions": next_actions_verify,
        },
        "checks": checks,
        "counts": {
            "pass": sum(1 for check in checks if check.get("status") == "PASS"),
            "open": sum(1 for check in checks if check.get("status") in {"OPEN", "WARN", "UNVERIFIED"}),
            "fail": len(failed),
            "total": len(checks),
        },
        "verification_commands": verification_commands,
    }


def run_release_handoff(args: argparse.Namespace, cfg: Settings) -> int:
    report = build_release_handoff_report(
        cfg,
        github_workflow=args.github_workflow,
        probe_workflow=args.probe_workflow,
        refresh_certification=args.refresh_certification or bool(args.refresh_step),
        refresh_steps=args.refresh_step,
        refresh_timeout_seconds=args.refresh_timeout_seconds,
    )
    emit_payload(report, args.format)
    if report["status"] == "RELEASE_HANDOFF_FAILED":
        return 2
    if args.strict and report["status"] != "RELEASE_HANDOFF_READY":
        return 2
    return 0


def _audit_status(*statuses: str | None) -> str:
    normalized = {str(status or "UNVERIFIED") for status in statuses}
    if "FAIL" in normalized:
        return "FAIL"
    if "BLOCKED" in normalized:
        return "BLOCKED"
    if "OPEN" in normalized:
        return "OPEN"
    if "WARN" in normalized:
        return "OPEN"
    if "UNVERIFIED" in normalized:
        return "UNVERIFIED"
    return "PASS"


def _audit_status_from_value(status: str | None, *, pass_values: set[str]) -> str:
    normalized = str(status or "UNVERIFIED")
    if normalized in pass_values:
        return "PASS"
    if normalized in {"PASS", "OPEN", "BLOCKED", "FAIL", "UNVERIFIED"}:
        return normalized
    if normalized == "WARN":
        return "OPEN"
    if "BLOCKED" in normalized:
        return "BLOCKED"
    if "FAIL" in normalized or "FAILED" in normalized or "ERROR" in normalized:
        return "FAIL"
    if "OPEN" in normalized or "MISSING" in normalized or "STALE" in normalized:
        return "OPEN"
    return "UNVERIFIED"


def _release_state_status(release_state: dict[str, Any], state_name: str) -> str:
    for state in release_state.get("states", []):
        if isinstance(state, dict) and state.get("state") == state_name:
            status = state.get("status")
            return str(status) if status else "UNVERIFIED"
    return "UNVERIFIED"


def _release_state_evidence(release_state: dict[str, Any], state_name: str) -> str:
    for state in release_state.get("states", []):
        if isinstance(state, dict) and state.get("state") == state_name:
            evidence = state.get("evidence")
            return str(evidence) if evidence else "No evidence recorded."
    return "Release state was not present in the release-state report."


def _product_requirement_row(product_audit: dict[str, Any], requirement_id: str) -> dict[str, Any]:
    for row in product_audit.get("requirements", []):
        if isinstance(row, dict) and row.get("requirement_id") == requirement_id:
            return row
    return {"requirement_id": requirement_id, "status": "UNVERIFIED", "evidence": "Requirement was not present."}


def _completion_requirement(
    requirement_id: str,
    requirement: str,
    status: str,
    evidence: str,
    gap: str,
    next_step: str,
) -> dict[str, str]:
    return {
        "requirement_id": requirement_id,
        "requirement": requirement,
        "status": status,
        "evidence": evidence,
        "gap": gap,
        "next_step": next_step,
    }


def _completion_requirement_from_product(row: dict[str, Any]) -> dict[str, str]:
    requirement_id = str(row.get("requirement_id") or "unverified_product_requirement")
    return _completion_requirement(
        requirement_id,
        str(row.get("requirement") or requirement_id),
        str(row.get("status") or "UNVERIFIED"),
        str(row.get("evidence") or ""),
        str(row.get("gap") or ""),
        str(row.get("next_step") or "Complete and verify this product-audit requirement."),
    )


def _completion_hosted_governance_evidence(
    *,
    include_github: bool,
    hosted_governance_status: str,
    dashboard: dict[str, Any],
    release_state: dict[str, Any],
) -> str:
    github_actions = dashboard.get("github_actions")
    if not isinstance(github_actions, dict):
        github_actions = {}
    support_summary = github_actions.get("support_summary")
    if not isinstance(support_summary, dict):
        support_summary = {}
    startup_blocker = github_actions.get("startup_blocker")
    if not isinstance(startup_blocker, dict):
        startup_blocker = {}
    check_suite_counts = support_summary.get("check_suite_counts")
    if not isinstance(check_suite_counts, dict):
        check_suite_counts = {}

    current_head_run_ids = _compact_id_list(support_summary.get("current_head_startup_run_ids"))
    suspected_causes = _compact_id_list(startup_blocker.get("suspected_causes"))
    parts = [
        f"include_github={include_github}",
        f"hosted_governance_status={hosted_governance_status}",
    ]
    if support_summary.get("classification"):
        parts.append(f"support_classification={support_summary.get('classification')}")
    if current_head_run_ids:
        parts.append(f"current_head_startup_run_ids={current_head_run_ids}")
    if check_suite_counts:
        parts.append(
            "check_suite_counts="
            f"github_actions:{check_suite_counts.get('github_actions')} "
            f"zero_check_run_startup_failures:{check_suite_counts.get('github_actions_zero_check_run_startup_failures')} "
            f"queued_external:{check_suite_counts.get('queued_external')}"
        )
    if suspected_causes:
        parts.append(f"suspected_causes={suspected_causes}")
    parts.extend(
        [
            f"github_governance={_release_state_evidence(release_state, 'GITHUB_GOVERNANCE_OPEN')}",
            f"governed_release={_release_state_evidence(release_state, 'GOVERNED_RELEASE_READY')}",
        ]
    )
    return " ".join(parts)


def build_completion_audit_report(
    cfg: Settings,
    *,
    include_github: bool = False,
    github_workflow: str = "CI",
    probe_workflow: str = "CI Startup Probe",
) -> dict[str, Any]:
    product_audit = _cli.build_product_audit(cfg)
    release_state = _cli.build_release_state_report(
        cfg,
        include_github=include_github,
        github_workflow=github_workflow,
    )
    dashboard = _cli.build_release_dashboard_report(
        cfg,
        include_github=include_github,
        github_workflow=github_workflow,
        probe_workflow=probe_workflow,
    )
    git_payload = release_state.get("git", {}) if isinstance(release_state.get("git"), dict) else {}
    receipt_summary = dashboard.get("current_head_receipts_summary", {})
    if not isinstance(receipt_summary, dict):
        receipt_summary = {}

    installable_cli = _product_requirement_row(product_audit, "installable_cli")
    readiness_diagnostics = _product_requirement_row(product_audit, "readiness_diagnostics")
    permissioned_sources = _product_requirement_row(product_audit, "permission_gated_user_directory")
    document_ingestion = _product_requirement_row(product_audit, "document_ingestion")
    citations = _product_requirement_row(product_audit, "source_lineage_citations")
    retrieval = _product_requirement_row(product_audit, "local_retrieval_strategies")
    semantic_store = _product_requirement_row(product_audit, "semantic_vector_store")
    memory = _product_requirement_row(product_audit, "personalization_memory")
    tools = _product_requirement_row(product_audit, "tool_use_and_actions")
    package = _product_requirement_row(product_audit, "source_artifact_packaging")
    advanced_capability_requirements = [
        _product_requirement_row(product_audit, "advanced_gis_processing"),
        _product_requirement_row(product_audit, "state_of_art_ocr_analysis"),
        _product_requirement_row(product_audit, "governed_web_browsing"),
        _product_requirement_row(product_audit, "coding_programming_expertise"),
        _product_requirement_row(product_audit, "transparency_objectivity_governance"),
    ]

    local_release_status = _release_state_status(release_state, "LOCAL_RELEASE_CERTIFIED")
    fresh_clone_status = _release_state_status(release_state, "FRESH_CLONE_CERTIFIED")
    source_artifact_packaging_status = _release_state_status(release_state, "SOURCE_ARTIFACT_PACKAGING")
    source_artifact_status = _release_state_status(release_state, "SOURCE_ARTIFACT_CERTIFIED")
    python_dist_status = _release_state_status(release_state, "PYTHON_DIST_CERTIFIED")
    answer_trace_status = _release_state_status(release_state, "ANSWER_TRACE_QUALITY_CERTIFIED")
    retrieval_quality_status = _release_state_status(release_state, "RETRIEVAL_QUALITY_CERTIFIED")
    operator_workflow_status = _release_state_status(release_state, "OPERATOR_WORKFLOW_CERTIFIED")
    github_governance_status = _release_state_status(release_state, "GITHUB_GOVERNANCE_OPEN")
    governed_release_status = _release_state_status(release_state, "GOVERNED_RELEASE_READY")

    remote_branch_status = str(dashboard.get("remote_branch_status") or "UNVERIFIED")
    distribution_manifest_status = str(dashboard.get("distribution_manifest_status") or "UNVERIFIED")
    governance_report_status = str(dashboard.get("governance_report_status") or "UNVERIFIED")
    hosted_governance_status = str(dashboard.get("hosted_governance_status") or "UNVERIFIED")
    remote_branch_audit_status = (
        "PASS"
        if remote_branch_status == "PASS"
        else "UNVERIFIED"
        if remote_branch_status == "UNVERIFIED"
        else "OPEN"
    )
    distribution_manifest_audit_status = _audit_status_from_value(
        distribution_manifest_status,
        pass_values={"DISTRIBUTION_MANIFEST_VERIFIED"},
    )
    governance_report_audit_status = _audit_status_from_value(
        governance_report_status,
        pass_values={"GOVERNANCE_REPORT_VERIFIED"},
    )
    hosted_governance_audit_status = _audit_status_from_value(hosted_governance_status, pass_values={"PASS"})

    current_head_receipts_status = (
        "PASS"
        if receipt_summary.get("total", 0) >= len(REQUIRED_DISTRIBUTION_RECEIPTS)
        and receipt_summary.get("valid") == receipt_summary.get("total")
        and receipt_summary.get("invalid") == 0
        else "OPEN"
    )

    requirements = [
        _completion_requirement(
            "canonical_repo_state",
            "Development starts from the canonical mucaro-ai repository with clean Git state, upstream binding, and current-head release receipts.",
            _audit_status(
                _release_state_status(release_state, "CANONICAL_LOCAL"),
                remote_branch_audit_status,
                current_head_receipts_status,
            ),
            (
                f"head_sha={git_payload.get('head_sha')} "
                f"upstream={git_payload.get('upstream')} "
                f"worktree_clean={git_payload.get('worktree_clean')} "
                f"remote_branch_status={remote_branch_status} "
                f"receipt_count={receipt_summary.get('total')}"
            ),
            "" if current_head_receipts_status == "PASS" else "Current HEAD does not yet have the full expected exact-head receipt set.",
            "Rerun exact-head certification receipts after every commit and push the canonical branch.",
        ),
        _completion_requirement(
            "hardened_cli_workflows",
            "CLI workflows are installable, documented through supported commands, locally certified, and safe for automation.",
            _audit_status(
                str(installable_cli.get("status")),
                str(readiness_diagnostics.get("status")),
                local_release_status,
            ),
            (
                f"installable_cli={installable_cli.get('status')} "
                f"readiness_diagnostics={readiness_diagnostics.get('status')} "
                f"local_release={_release_state_evidence(release_state, 'LOCAL_RELEASE_CERTIFIED')}"
            ),
            "" if local_release_status == "PASS" else "The current HEAD has not passed local release certification.",
            "Run python3 scripts/certify_release.py on the exact current HEAD.",
        ),
        _completion_requirement(
            "measurable_retrieval_quality",
            "Retrieval quality is measured by exact-head evaluation receipts, not inferred from implementation presence.",
            _audit_status(str(retrieval.get("status")), str(semantic_store.get("status")), retrieval_quality_status),
            (
                f"local_retrieval={retrieval.get('status')} "
                f"semantic_store={semantic_store.get('status')} "
                f"quality={_release_state_evidence(release_state, 'RETRIEVAL_QUALITY_CERTIFIED')}"
            ),
            "" if retrieval_quality_status == "PASS" else "Retrieval quality receipt is missing or stale for current HEAD.",
            "Run python3 scripts/certify_retrieval_quality.py and expand fixtures before claiming larger-corpus quality.",
        ),
        _completion_requirement(
            "permissioned_source_ingestion",
            "Source ingestion is permission-gated and certified through the operator workflow path.",
            _audit_status(
                str(permissioned_sources.get("status")),
                str(document_ingestion.get("status")),
                operator_workflow_status,
            ),
            (
                f"directory_permission={permissioned_sources.get('status')} "
                f"document_ingestion={document_ingestion.get('status')} "
                f"operator_workflow={_release_state_evidence(release_state, 'OPERATOR_WORKFLOW_CERTIFIED')}"
            ),
            str(document_ingestion.get("gap") or "") if operator_workflow_status == "PASS" else "Operator workflow certification is missing or stale for current HEAD.",
            "Keep new parsers behind explicit grants and source-lineage manifests.",
        ),
        _completion_requirement(
            "cited_answer_traceability",
            "Generated answers preserve citations, chunk bindings, and answer traces with exact-head quality certification.",
            _audit_status(str(citations.get("status")), answer_trace_status),
            (
                f"source_lineage_citations={citations.get('status')} "
                f"quality={_release_state_evidence(release_state, 'ANSWER_TRACE_QUALITY_CERTIFIED')}"
            ),
            "" if answer_trace_status == "PASS" else "Answer-trace quality receipt is missing or stale for current HEAD.",
            "Run python3 scripts/certify_answer_trace_quality.py after answer or citation changes.",
        ),
        _completion_requirement(
            "explicit_memory_controls",
            "Memory is explicit, user-controlled, locally auditable, and covered by operator workflow certification.",
            _audit_status(str(memory.get("status")), operator_workflow_status),
            (
                f"personalization_memory={memory.get('status')} "
                f"operator_workflow={_release_state_evidence(release_state, 'OPERATOR_WORKFLOW_CERTIFIED')}"
            ),
            "" if operator_workflow_status == "PASS" else "Operator workflow receipt is missing or stale for current HEAD.",
            "Keep memory controls separate from cited source evidence and rerun operator certification after memory changes.",
        ),
        _completion_requirement(
            "approved_tool_execution",
            "Tool execution is allowlisted, approval-gated, audited, and covered by operator workflow certification.",
            _audit_status(str(tools.get("status")), operator_workflow_status),
            (
                f"tool_use_and_actions={tools.get('status')} "
                f"operator_workflow={_release_state_evidence(release_state, 'OPERATOR_WORKFLOW_CERTIFIED')}"
            ),
            "" if operator_workflow_status == "PASS" else "Tool approval/audit workflow receipt is missing or stale for current HEAD.",
            "Add write/action tools only with explicit policy, approval, denial, and audit tests.",
        ),
        *[
            _completion_requirement_from_product(row)
            for row in advanced_capability_requirements
        ],
        _completion_requirement(
            "repeatable_fresh_clone_certification",
            "A clean clone can reproduce the launcher and release gates from the current HEAD.",
            fresh_clone_status,
            _release_state_evidence(release_state, "FRESH_CLONE_CERTIFIED"),
            "" if fresh_clone_status == "PASS" else "Fresh-clone certification is missing or stale for current HEAD.",
            f"Run python3 scripts/certify_fresh_clone.py --ref {git_payload.get('head_sha') or 'main'}.",
        ),
        _completion_requirement(
            "production_quality_packaging_path",
            "Source artifact, Python distribution, distribution manifest, and governance handoff artifacts are reproducible and current-head verified.",
            _audit_status(
                str(package.get("status")),
                source_artifact_packaging_status,
                source_artifact_status,
                python_dist_status,
                distribution_manifest_audit_status,
                governance_report_audit_status,
            ),
            (
                f"package_requirement={package.get('status')} "
                f"source_packaging={_release_state_evidence(release_state, 'SOURCE_ARTIFACT_PACKAGING')} "
                f"source_artifact={_release_state_evidence(release_state, 'SOURCE_ARTIFACT_CERTIFIED')} "
                f"python_dist={_release_state_evidence(release_state, 'PYTHON_DIST_CERTIFIED')} "
                f"distribution_manifest={distribution_manifest_status} "
                f"governance_report={governance_report_status}"
            ),
            "" if distribution_manifest_status == "DISTRIBUTION_MANIFEST_VERIFIED" else "Distribution manifest or governance artifact is not verified for current HEAD.",
            "Rebuild and verify package artifacts, distribution manifest, and governance report after every release-support change.",
        ),
        _completion_requirement(
            "hosted_governance",
            "Hosted CI, tag binding, branch governance, and GitHub diagnostics prove the governed release boundary.",
            _audit_status(
                hosted_governance_audit_status if include_github else "UNVERIFIED",
                github_governance_status,
                governed_release_status,
            ),
            _completion_hosted_governance_evidence(
                include_github=include_github,
                hosted_governance_status=hosted_governance_status,
                dashboard=dashboard,
                release_state=release_state,
            ),
            "Hosted governance is not proven at current HEAD." if hosted_governance_status != "PASS" else "",
            "Repair hosted Actions startup, enable branch protection when available, and rerun with --include-github.",
        ),
    ]

    counts = {
        "pass": sum(1 for row in requirements if row["status"] == "PASS"),
        "open": sum(1 for row in requirements if row["status"] == "OPEN"),
        "blocked": sum(1 for row in requirements if row["status"] == "BLOCKED"),
        "fail": sum(1 for row in requirements if row["status"] == "FAIL"),
        "unverified": sum(1 for row in requirements if row["status"] == "UNVERIFIED"),
        "total": len(requirements),
    }
    status = (
        "COMPLETION_AUDIT_FAIL"
        if counts["fail"]
        else "COMPLETION_AUDIT_BLOCKED"
        if counts["blocked"]
        else "COMPLETION_AUDIT_READY"
        if counts["pass"] == counts["total"]
        else "COMPLETION_AUDIT_OPEN"
    )
    blockers = [
        f"{row['requirement_id']}={row['status']}:{row['gap'] or row['next_step']}"
        for row in requirements
        if row["status"] != "PASS"
    ]
    next_commands = sorted(
        set(
            str(command)
            for command in [
                *release_state.get("next_commands", []),
                *dashboard.get("next_commands", []),
                "mucaro audit completion --include-github --format text",
            ]
        )
    )
    return {
        "status": status,
        "objective": product_audit.get("objective"),
        "version": package_version(),
        "project_root": str(cfg.project_root),
        "include_github": include_github,
        "readiness_percent": round((counts["pass"] / counts["total"]) * 100, 1) if counts["total"] else 0.0,
        "counts": counts,
        "current_state": release_state.get("current_state"),
        "highest_local_state": release_state.get("highest_local_state"),
        "head_sha": git_payload.get("head_sha"),
        "release_state_status": release_state.get("status"),
        "release_dashboard_status": dashboard.get("status"),
        "hosted_governance_status": hosted_governance_status,
        "current_head_receipts_summary": receipt_summary,
        "requirements": requirements,
        "blockers": sorted(set(blockers)),
        "next_commands": next_commands,
    }


def build_release_support_bundle(
    cfg: Settings,
    *,
    github_workflow: str = "CI",
    probe_workflow: str = "CI Startup Probe",
    output_path: Path | None = None,
    save: bool = False,
) -> dict[str, Any]:
    governance_report = None
    if save or output_path is not None:
        governance_report = ensure_release_governance_report_for_support_bundle(
            cfg,
            github_workflow=github_workflow,
            probe_workflow=probe_workflow,
        )

    dashboard = _cli.build_release_dashboard_report(
        cfg,
        include_github=True,
        github_workflow=github_workflow,
        probe_workflow=probe_workflow,
    )
    github_actions = dashboard.get("github_actions", {})
    if not isinstance(github_actions, dict):
        github_actions = {}
    support_summary = github_actions.get("support_summary", {})
    if not isinstance(support_summary, dict):
        support_summary = {}
    startup_blocker = github_actions.get("startup_blocker", {})
    if not isinstance(startup_blocker, dict):
        startup_blocker = {}

    checks = [
        _certification_gate(
            "dashboard_not_failed",
            "PASS" if dashboard.get("status") != "RELEASE_DASHBOARD_FAIL" else "FAIL",
            str(dashboard.get("status")),
        ),
        _certification_gate(
            "github_diagnostic_present",
            "PASS" if github_actions.get("status") else "FAIL",
            str(github_actions.get("status")),
        ),
        _certification_gate(
            "support_classification",
            "PASS" if support_summary.get("classification") else "WARN",
            str(support_summary.get("classification") or "missing"),
        ),
    ]
    if governance_report is not None:
        checks.append(
            _certification_gate(
                "governance_report_ready",
                "PASS"
                if governance_report.get("status") == "GOVERNANCE_REPORT_READY_FOR_SUPPORT"
                else "FAIL",
                str(governance_report.get("status")),
            )
        )
    failed = [check for check in checks if check.get("status") == "FAIL"]
    case_status = (
        "HOSTED_GOVERNANCE_OPEN"
        if dashboard.get("hosted_governance_status") == "OPEN"
        else "GOVERNED_RELEASE_READY"
        if dashboard.get("status") == "RELEASE_DASHBOARD_READY"
        else "LOCAL_EVIDENCE_INCOMPLETE"
    )
    next_actions = sorted(
        set(
            str(action)
            for action in [
                *github_actions.get("next_actions", []),
                *dashboard.get("blockers", []),
            ]
        )
    )
    report = {
        "status": "SUPPORT_BUNDLE_FAILED" if failed else "SUPPORT_BUNDLE_READY",
        "version": package_version(),
        "project_root": str(cfg.project_root),
        "head_sha": dashboard.get("head_sha"),
        "case_status": case_status,
        "dashboard_status": dashboard.get("status"),
        "support_classification": support_summary.get("classification"),
        "github_actions_status": github_actions.get("status"),
        "startup_blocker": startup_blocker,
        "support_summary": support_summary,
        "governance_report": governance_report,
        "dashboard": dashboard,
        "checks": checks,
        "blockers": dashboard.get("blockers", []),
        "next_actions": next_actions,
        "reproduction_commands": [
            "mucaro release dashboard --include-github --format text",
            "mucaro certify github-actions --format text",
            "mucaro release governance-report --save --format text",
            "mucaro package distribution-manifest --save --format text",
        ],
    }
    if save or output_path is not None:
        head_sha = str(report.get("head_sha") or "unknown")
        path = output_path or cfg.project_root / SUPPORT_BUNDLE_DIR / f"support-bundle-{head_sha[:12]}.json"
        if not path.is_absolute():
            path = cfg.project_root / path
        path.parent.mkdir(parents=True, exist_ok=True)
        artifact = {
            "schema_version": SUPPORT_BUNDLE_SCHEMA_VERSION,
            "created_utc": _utc_now(),
            "bundle": report,
        }
        path.write_text(json.dumps(artifact, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        report["export"] = {
            "path": str(path),
            "sha256": _sha256_file(path),
            "size_bytes": path.stat().st_size,
            "schema_version": SUPPORT_BUNDLE_SCHEMA_VERSION,
        }
    return report


def verify_release_support_bundle(
    cfg: Settings,
    artifact_path: Path,
    *,
    require_current_head: bool = False,
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    path = artifact_path if artifact_path.is_absolute() else cfg.project_root / artifact_path
    checks: list[dict[str, str]] = []
    artifact: dict[str, Any] | None = None
    artifact_sha256: str | None = None
    artifact_size_bytes: int | None = None

    if path.exists() and path.is_file():
        checks.append(_certification_gate("artifact_exists", "PASS", str(path)))
        artifact_sha256 = _sha256_file(path)
        artifact_size_bytes = path.stat().st_size
        checks.append(_certification_gate("artifact_sha256", "PASS", artifact_sha256))
        if expected_sha256:
            expected = expected_sha256.strip().lower()
            checks.append(
                _certification_gate(
                    "expected_sha256",
                    "PASS" if artifact_sha256 == expected else "FAIL",
                    f"expected={expected} actual={artifact_sha256}",
                )
            )
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            loaded = None
            checks.append(_certification_gate("artifact_json", "FAIL", str(exc)))
        if isinstance(loaded, dict):
            artifact = loaded
            checks.append(_certification_gate("artifact_json", "PASS", "valid JSON object"))
        elif loaded is not None:
            checks.append(_certification_gate("artifact_json", "FAIL", "top-level JSON value is not an object"))
    else:
        checks.append(_certification_gate("artifact_exists", "FAIL", str(path)))

    bundle: dict[str, Any] | None = None
    if artifact is not None:
        schema_version = artifact.get("schema_version")
        checks.append(
            _certification_gate(
                "schema_version",
                "PASS" if schema_version == SUPPORT_BUNDLE_SCHEMA_VERSION else "FAIL",
                str(schema_version),
            )
        )
        created_ok, created_detail = _parse_utc_timestamp(artifact.get("created_utc"))
        checks.append(_certification_gate("created_utc", "PASS" if created_ok else "FAIL", created_detail))
        raw_bundle = artifact.get("bundle")
        if isinstance(raw_bundle, dict):
            bundle = raw_bundle
            checks.append(_certification_gate("bundle_payload", "PASS", "bundle object present"))
        else:
            checks.append(_certification_gate("bundle_payload", "FAIL", "bundle object missing"))

    head_sha: str | None = None
    case_status = None
    dashboard_status = None
    support_classification = None
    github_actions_status = None
    if bundle is not None:
        raw_head_sha = bundle.get("head_sha")
        if _is_hex_sha(raw_head_sha):
            head_sha = str(raw_head_sha)
            checks.append(_certification_gate("bundle_head_sha", "PASS", head_sha))
        else:
            checks.append(_certification_gate("bundle_head_sha", "FAIL", str(raw_head_sha)))
        case_status = bundle.get("case_status")
        checks.append(
            _certification_gate(
                "case_status",
                "PASS" if isinstance(case_status, str) and bool(case_status) else "FAIL",
                str(case_status),
            )
        )
        dashboard = bundle.get("dashboard")
        dashboard_status = bundle.get("dashboard_status")
        checks.append(
            _certification_gate(
                "dashboard_payload",
                "PASS" if isinstance(dashboard, dict) and dashboard_status else "FAIL",
                str(dashboard_status),
            )
        )
        support_classification = bundle.get("support_classification")
        github_actions_status = bundle.get("github_actions_status")

    current_head: str | None = None
    if require_current_head:
        head_ok, current_head_output = _cli._git_output(cfg, ["rev-parse", "HEAD"])
        current_head = current_head_output if head_ok else None
        checks.append(
            _certification_gate(
                "current_head_binding",
                "PASS" if head_ok and head_sha == current_head_output else "FAIL",
                f"bundle_head={head_sha} current_head={current_head_output if head_ok else current_head_output or 'unavailable'}",
            )
        )

    failed = [check for check in checks if check["status"] == "FAIL"]
    return {
        "status": "SUPPORT_BUNDLE_VERIFIED" if not failed else "SUPPORT_BUNDLE_VERIFY_FAILED",
        "project_root": str(cfg.project_root),
        "artifact_path": str(path),
        "artifact": {
            "path": str(path),
            "sha256": artifact_sha256,
            "size_bytes": artifact_size_bytes,
            "schema_version": artifact.get("schema_version") if artifact else None,
            "created_utc": artifact.get("created_utc") if artifact else None,
        },
        "head_sha": head_sha,
        "current_head": current_head,
        "case_status": case_status,
        "dashboard_status": dashboard_status,
        "support_classification": support_classification,
        "github_actions_status": github_actions_status,
        "checks": checks,
    }


def run_release_support_bundle(args: argparse.Namespace, cfg: Settings) -> int:
    if args.verify:
        report = _cli.verify_release_support_bundle(
            cfg,
            args.verify,
            require_current_head=args.require_current_head,
            expected_sha256=args.expected_sha256,
        )
        emit_payload(report, args.format)
        return 0 if report["status"] == "SUPPORT_BUNDLE_VERIFIED" else 2
    if args.require_current_head or args.expected_sha256:
        raise MucaroCLIError("ERROR_SUPPORT_BUNDLE_VERIFY_OPTION", "--require-current-head and --expected-sha256 require --verify")
    report = _cli.build_release_support_bundle(
        cfg,
        github_workflow=args.github_workflow,
        probe_workflow=args.probe_workflow,
        output_path=args.output,
        save=args.save or args.output is not None,
    )
    emit_payload(report, args.format)
    return 0 if report["status"] == "SUPPORT_BUNDLE_READY" else 2


def run_release_governance_report(args: argparse.Namespace, cfg: Settings) -> int:
    if args.verify:
        report = _cli.verify_release_governance_report(
            cfg,
            args.verify,
            require_current_head=args.require_current_head,
            expected_sha256=args.expected_sha256,
        )
        emit_payload(report, args.format)
        return 0 if report["status"] == "GOVERNANCE_REPORT_VERIFIED" else 2
    if args.require_current_head or args.expected_sha256:
        raise MucaroCLIError("ERROR_GOVERNANCE_REPORT_VERIFY_OPTION", "--require-current-head and --expected-sha256 require --verify")
    report = _cli.build_release_governance_report(
        cfg,
        github_workflow=args.github_workflow,
        probe_workflow=args.probe_workflow,
    )
    if args.save or args.output:
        report = {**report, "export": write_release_governance_report(cfg, report, output_path=args.output)}
    emit_payload(report, args.format)
    if args.strict and report["status"] != "GOVERNANCE_REPORT_READY":
        return 2
    return 0


def run_release_receipts(args: argparse.Namespace, cfg: Settings) -> int:
    receipts = _cli.list_release_receipts(cfg.project_root)
    current_head = None
    if args.current_head:
        head_ok, head_sha = _cli._git_output(cfg, ["rev-parse", "HEAD"])
        current_head = head_sha if head_ok else None
        receipts = [row for row in receipts if row.get("head_sha") == current_head]
    payload = {
        "status": "RELEASE_RECEIPTS_OK",
        "project_root": str(cfg.project_root),
        "current_head": current_head,
        "count": len(receipts),
        "summary": summarize_release_receipts(receipts),
        "receipts": receipts,
    }
    emit_payload(payload, args.format)
    return 0


def _emit_release_scope_text(payload: dict[str, Any]) -> None:
    print(payload.get("status"))
    if payload.get("release_status_line"):
        print(payload["release_status_line"])
    denominator = payload.get("denominator") or {}
    if denominator:
        states = denominator.get("by_state", {})
        print(f"denominator={denominator.get('total')} " + " ".join(f"{key}={value}" for key, value in states.items()))
        print(f"arithmetic_closes={denominator.get('arithmetic_closes')}")
    for name, value in (payload.get("conditions") or {}).items():
        print(f"condition {name}={value}")
    for name, ids in (payload.get("residue") or {}).items():
        print(f"residue {name}={len(ids)} {','.join(ids)}")
    for error in payload.get("errors", []):
        print(f"{error['code']} {error['detail']}")


def run_release_scope_validate(args: argparse.Namespace, cfg: Settings) -> int:
    payload = validate_release_scope(cfg.project_root)
    if args.format == "json":
        emit_payload(payload, "json")
    else:
        _emit_release_scope_text(payload)
    return 0 if payload["status"] == "RELEASE_SCOPE_VALID" else 1


def run_release_scope_status(args: argparse.Namespace, cfg: Settings) -> int:
    payload = compute_release_status(cfg.project_root)
    if getattr(args, "write_doc", False) and payload["status"] != "MUCARO_AI_RELEASE_SCOPE_INVALID":
        payload["status_doc"] = str(write_status_doc(cfg.project_root, payload))
    if args.format == "json":
        emit_payload(payload, "json")
    else:
        _emit_release_scope_text({**payload, "errors": payload["validation"].get("errors", [])})
    return 0 if payload["status"] != "MUCARO_AI_RELEASE_SCOPE_INVALID" else 1


def run_release_scope_snapshot(args: argparse.Namespace, cfg: Settings) -> int:
    tests = {"recorded": bool(args.pytest_summary), "backend_pytest": args.pytest_summary}
    build = {
        "frontend_build": args.frontend_build,
        "frontend_dist_present": (cfg.project_root / "frontend" / "dist" / "index.html").is_file(),
    }
    snapshot = capture_state_snapshot(
        cfg.project_root,
        tests=tests,
        build=build,
        connected_resources=args.connected_resource,
        known_boundaries=args.boundary,
    )
    path = write_state_snapshot(cfg.project_root, snapshot, Path(args.output) if args.output else None)
    payload = {"status": "RELEASE_STATE_SNAPSHOT_OK", "path": str(path), "snapshot": snapshot}
    emit_payload(payload if args.format == "json" else {"status": payload["status"]}, args.format)
    return 0


def run_release_scope_freeze(args: argparse.Namespace, cfg: Settings) -> int:
    index = freeze_release_scope(cfg.project_root, args.label)
    emit_payload({"status": "RELEASE_SCOPE_FROZEN", **index}, args.format)
    return 0


def run_release_receipt_show(args: argparse.Namespace, cfg: Settings) -> int:
    payload = find_release_receipt(cfg.project_root, args.receipt_id)
    if payload is None:
        raise MucaroCLIError("ERROR_RELEASE_RECEIPT_NOT_FOUND", args.receipt_id)
    payload = {
        "status": "RELEASE_RECEIPT_OK",
        "project_root": str(cfg.project_root),
        "receipt_id": args.receipt_id,
        **payload,
    }
    emit_payload(payload, args.format)
    return 0


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _format_gh_error(output: str) -> str:
    if not output:
        return "gh command failed"
    try:
        payload, _end = json.JSONDecoder().raw_decode(output)
    except json.JSONDecodeError:
        return output
    if not isinstance(payload, dict):
        return output
    message = payload.get("message")
    status = payload.get("status")
    if not message:
        return output
    prefix = f"HTTP {status}: " if status else ""
    details = []
    for line in output[_end:].splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("gh: "):
            line = line[4:].strip()
        duplicate_status = f"{message} (HTTP {status})" if status else message
        if line in {message, duplicate_status}:
            continue
        if line and line not in details:
            details.append(line)
    suffix = f"; {'; '.join(details)}" if details else ""
    return f"{prefix}{message}{suffix}"


def _gh_error_required_scope(error: str | None) -> str | None:
    if not error:
        return None
    match = re.search(r'needs the "([^"]+)" scope', error)
    return match.group(1) if match else None


def _github_repo_from_origin(remote_url: str | None) -> str | None:
    if not remote_url:
        return None
    value = remote_url.strip()
    if value.startswith("git@github.com:"):
        path = value.split(":", 1)[1]
    else:
        parsed = urlparse(value)
        if parsed.hostname != "github.com":
            return None
        path = parsed.path.lstrip("/")
    if path.endswith(".git"):
        path = path[:-4]
    parts = [part for part in path.split("/") if part]
    if len(parts) != 2:
        return None
    return f"{parts[0]}/{parts[1]}"


def _gh_json(cfg: Settings, args: list[str]) -> tuple[bool, Any, str]:
    ok, output = _cli._command_output(cfg, ["gh", *args])
    if not ok:
        return False, None, _format_gh_error(output)
    try:
        return True, json.loads(output), output
    except json.JSONDecodeError as exc:
        return False, None, f"invalid gh JSON: {exc}"


def _find_remote_tag_commit(cfg: Settings, tag_name: str, head_sha: str | None) -> tuple[bool, str]:
    ok, output = _cli._git_output(cfg, ["ls-remote", "origin", f"refs/tags/{tag_name}", f"refs/tags/{tag_name}^{{}}"])
    if not ok:
        return False, output or "remote tag lookup failed"
    dereferenced = None
    direct = None
    for line in output.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        sha, ref = parts
        if ref.endswith("^{}"):
            dereferenced = sha
        else:
            direct = sha
    resolved = dereferenced or direct
    if not resolved:
        return False, "remote tag not found"
    if head_sha and resolved != head_sha:
        return False, f"{tag_name} -> {resolved}, expected {head_sha}"
    return True, f"{tag_name} -> {resolved}"


def _run_failed_before_jobs(latest: dict[str, Any], jobs_count: int | None) -> bool:
    return (
        latest.get("status") == "completed"
        and latest.get("conclusion") == "startup_failure"
        and jobs_count == 0
    )


def _github_startup_blocker(
    *,
    ci_latest: dict[str, Any] | None,
    ci_jobs_count: int | None,
    probe_latest: dict[str, Any] | None = None,
    probe_jobs_count: int | None = None,
    branch_protection_error: str | None = None,
    billing_error: str | None = None,
    self_hosted_runner_count: int | None = None,
) -> dict[str, Any]:
    ci_before_jobs = bool(ci_latest and _run_failed_before_jobs(ci_latest, ci_jobs_count))
    probe_before_jobs = bool(probe_latest and _run_failed_before_jobs(probe_latest, probe_jobs_count))
    isolated = ci_before_jobs and (probe_latest is None or probe_before_jobs)
    suspected_causes: list[str] = []
    next_actions: list[str] = []
    if isolated:
        suspected_causes.extend(["actions_billing_or_spending_limit", "hosted_runner_availability", "account_or_repository_policy"])
        next_actions.append("Inspect repository Settings -> Actions -> General and Settings -> Actions -> Runners.")
    if branch_protection_error and ("Upgrade to GitHub Pro" in branch_protection_error or "make this repository public" in branch_protection_error):
        suspected_causes.append("private_branch_protection_plan_gate")
        next_actions.append("Upgrade GitHub plan or make the repository public before enforcing private-repo branch protection.")
    if billing_error:
        suspected_causes.append("actions_billing_visibility_unverified")
        next_actions.append("Run `gh auth refresh -h github.com -s user` and inspect GitHub Actions billing/minutes.")
    return {
        "status": "FAIL" if isolated else "OPEN" if suspected_causes else "PASS",
        "ci_before_jobs": ci_before_jobs,
        "probe_before_jobs": probe_before_jobs,
        "isolated_before_jobs": isolated,
        "self_hosted_runner_count": self_hosted_runner_count,
        "branch_protection_error": branch_protection_error,
        "billing_error": billing_error,
        "suspected_causes": sorted(set(suspected_causes)),
        "next_actions": sorted(set(next_actions)),
    }


def build_github_governance_status(
    cfg: Settings,
    *,
    repo: str | None,
    branch: str | None,
    head_sha: str | None,
    tags_at_head: list[str],
    workflow_name: str = "CI",
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    github: dict[str, Any] = {
        "enabled": True,
        "repo": repo,
        "branch": branch,
        "workflow": workflow_name,
        "branch_protected": None,
        "required_status_checks": None,
        "latest_ci": None,
        "branch_protection_api": None,
        "startup_blocker": None,
        "remote_tag_bindings": [],
        "errors": [],
    }
    gates: list[dict[str, str]] = []

    if not repo:
        gates.append(_certification_gate("github_repo", "WARN", "origin is not a github.com repository"))
        return github, gates
    gates.append(_certification_gate("github_repo", "PASS", repo))

    if not branch:
        gates.append(_certification_gate("github_branch", "WARN", "branch unavailable"))
        return github, gates

    branch_ok, branch_payload, branch_error = _cli._gh_json(cfg, ["api", f"repos/{repo}/branches/{branch}"])
    if not branch_ok or not isinstance(branch_payload, dict):
        github["errors"].append(branch_error)
        gates.append(_certification_gate("github_branch_protection", "WARN", branch_error or "branch lookup failed"))
    else:
        protected = bool(branch_payload.get("protected"))
        github["branch_protected"] = protected
        protection = branch_payload.get("protection", {})
        required_checks = False
        if isinstance(protection, dict):
            required = protection.get("required_status_checks", {})
            if isinstance(required, dict):
                contexts = required.get("contexts") or []
                checks = required.get("checks") or []
                enforcement = required.get("enforcement_level")
                required_checks = bool(contexts or checks or enforcement == "non_admins")
        github["required_status_checks"] = required_checks
        detail = "protected" if protected else "unprotected"
        if protected and required_checks:
            detail = "protected with required status checks"
        gates.append(_certification_gate("github_branch_protection", "PASS" if protected else "WARN", detail))

    protection_error_for_blocker: str | None = None
    protection_api_ok, protection_api_payload, protection_api_error = _cli._gh_json(cfg, ["api", f"repos/{repo}/branches/{branch}/protection"])
    github["branch_protection_api"] = {"available": protection_api_ok}
    if protection_api_ok and isinstance(protection_api_payload, dict):
        github["branch_protection_api"]["required_status_checks"] = protection_api_payload.get("required_status_checks")
        gates.append(_certification_gate("github_branch_protection_api", "PASS", "branch protection endpoint readable"))
    else:
        protection_error_for_blocker = protection_api_error
        github["branch_protection_api"]["error"] = protection_api_error
        gates.append(_certification_gate("github_branch_protection_api", "WARN", protection_api_error or "branch protection endpoint unavailable"))

    ci_ok, ci_payload, ci_error = _cli._gh_json(
        cfg,
        [
            "run",
            "list",
            "--repo",
            repo,
            "--workflow",
            workflow_name,
            "--branch",
            branch,
            "--limit",
            "1",
            "--json",
            "databaseId,status,conclusion,headSha,url,name,event,createdAt,updatedAt",
        ],
    )
    if not ci_ok or not isinstance(ci_payload, list) or not ci_payload:
        github["errors"].append(ci_error)
        gates.append(_certification_gate("github_latest_ci", "WARN", ci_error or "latest CI lookup failed"))
    else:
        latest = ci_payload[0]
        if isinstance(latest, dict):
            jobs_count: int | None = None
            jobs_error: str | None = None
            if latest.get("status") == "completed" and latest.get("conclusion") == "startup_failure":
                jobs_count, jobs_error = _workflow_run_jobs_count(cfg, repo=repo, run_id=latest.get("databaseId"))
            latest_ci = {
                "database_id": latest.get("databaseId"),
                "status": latest.get("status"),
                "conclusion": latest.get("conclusion"),
                "head_sha": latest.get("headSha"),
                "url": latest.get("url"),
                "jobs_count": jobs_count,
                "startup_layer": "before_jobs" if _run_failed_before_jobs(latest, jobs_count) else None,
            }
            github["latest_ci"] = latest_ci
            ci_matches_head = not head_sha or latest.get("headSha") == head_sha
            ci_passed = latest.get("status") == "completed" and latest.get("conclusion") == "success"
            if ci_matches_head and ci_passed:
                run_evidence = _run_evidence(latest)
                detail = f"success {latest.get('headSha')}"
                if run_evidence:
                    detail = f"{detail} {run_evidence}"
                gates.append(_certification_gate("github_latest_ci", "PASS", detail))
            elif ci_matches_head and latest.get("status") == "completed":
                run_evidence = _run_evidence(latest)
                detail = f"{latest.get('status')} {latest.get('conclusion') or 'unknown'} {latest.get('headSha')}"
                if run_evidence:
                    detail = f"{detail} {run_evidence}"
                gates.append(
                    _certification_gate(
                        "github_latest_ci",
                        "FAIL",
                        detail,
                    )
                )
                if jobs_error:
                    gates.append(_certification_gate("github_ci_jobs_lookup", "WARN", jobs_error))
                elif _run_failed_before_jobs(latest, jobs_count):
                    gates.append(
                        _certification_gate(
                            "github_hosted_runner_startup",
                            "FAIL",
                            "workflow failed before GitHub created jobs; inspect Actions billing, spending limit, runner availability, and account policy",
                        )
                    )
                    github["startup_blocker"] = _github_startup_blocker(
                        ci_latest=latest,
                        ci_jobs_count=jobs_count,
                        branch_protection_error=protection_error_for_blocker,
                    )
            elif ci_matches_head:
                run_evidence = _run_evidence(latest)
                detail = f"{latest.get('status')} {latest.get('conclusion') or 'pending'} {latest.get('headSha')}"
                if run_evidence:
                    detail = f"{detail} {run_evidence}"
                gates.append(
                    _certification_gate(
                        "github_latest_ci",
                        "WARN",
                        detail,
                    )
                )
            else:
                run_evidence = _run_evidence(latest)
                detail = f"latest {latest.get('headSha')} does not match HEAD {head_sha}"
                if run_evidence:
                    detail = f"{detail} {run_evidence}"
                gates.append(
                    _certification_gate(
                        "github_latest_ci",
                        "FAIL",
                        detail,
                    )
                )

    if not tags_at_head:
        gates.append(_certification_gate("github_tag_binding", "WARN", "no local tag at HEAD"))
    else:
        for tag_name in tags_at_head:
            tag_ok, tag_detail = _cli._find_remote_tag_commit(cfg, tag_name, head_sha)
            github["remote_tag_bindings"].append({"tag": tag_name, "status": "PASS" if tag_ok else "FAIL", "detail": tag_detail})
            gates.append(_certification_gate("github_tag_binding", "PASS" if tag_ok else "FAIL", tag_detail))

    return github, gates


def _latest_workflow_run(
    cfg: Settings,
    *,
    repo: str,
    workflow_name: str,
    branch: str | None,
) -> tuple[dict[str, Any] | None, str | None]:
    args = [
        "run",
        "list",
        "--repo",
        repo,
        "--workflow",
        workflow_name,
        "--limit",
        "1",
        "--json",
        "databaseId,status,conclusion,headSha,url,name,event,createdAt,updatedAt",
    ]
    if branch:
        args.extend(["--branch", branch])
    ok, payload, error = _cli._gh_json(cfg, args)
    if not ok or not isinstance(payload, list) or not payload:
        return None, error or "workflow run lookup failed"
    latest = payload[0]
    if not isinstance(latest, dict):
        return None, "workflow run payload invalid"
    return latest, None


def _current_head_startup_failure_runs(
    cfg: Settings,
    *,
    repo: str,
    branch: str | None,
    head_sha: str | None,
) -> tuple[list[dict[str, Any]], str | None]:
    if not head_sha:
        return [], "head SHA unavailable"
    args = [
        "run",
        "list",
        "--repo",
        repo,
        "--limit",
        "10",
        "--json",
        "databaseId,status,conclusion,headSha,url,name,event,createdAt,updatedAt",
    ]
    if branch:
        args.extend(["--branch", branch])
    ok, payload, error = _cli._gh_json(cfg, args)
    if not ok or not isinstance(payload, list):
        return [], error or "current-head run lookup failed"

    runs: list[dict[str, Any]] = []
    for row in payload:
        if not isinstance(row, dict):
            continue
        if row.get("headSha") != head_sha:
            continue
        if row.get("event") != "push":
            continue
        if row.get("status") != "completed" or row.get("conclusion") != "startup_failure":
            continue
        jobs_count, jobs_error = _workflow_run_jobs_count(cfg, repo=repo, run_id=row.get("databaseId"))
        runs.append(
            {
                "database_id": row.get("databaseId"),
                "name": row.get("name"),
                "event": row.get("event"),
                "status": row.get("status"),
                "conclusion": row.get("conclusion"),
                "head_sha": row.get("headSha"),
                "url": row.get("url"),
                "created_at": row.get("createdAt"),
                "updated_at": row.get("updatedAt"),
                "jobs_count": jobs_count,
                "jobs_error": jobs_error,
                "startup_layer": "before_jobs" if _run_failed_before_jobs(row, jobs_count) else None,
            }
        )
    return runs, None


def _workflow_run_jobs_count(cfg: Settings, *, repo: str, run_id: Any) -> tuple[int | None, str | None]:
    if not run_id:
        return None, "run id unavailable"
    ok, payload, error = _cli._gh_json(cfg, ["api", f"repos/{repo}/actions/runs/{run_id}/jobs"])
    if not ok or not isinstance(payload, dict):
        return None, error or "workflow jobs lookup failed"
    total_count = payload.get("total_count")
    return total_count if isinstance(total_count, int) else None, None


def _commit_check_suites(cfg: Settings, *, repo: str, head_sha: str | None) -> tuple[dict[str, Any], str | None]:
    if not head_sha:
        return {"available": False, "total_count": None, "suites": []}, "head SHA unavailable"
    ok, payload, error = _cli._gh_json(cfg, ["api", f"repos/{repo}/commits/{head_sha}/check-suites"])
    if not ok or not isinstance(payload, dict):
        return {"available": False, "total_count": None, "suites": []}, error or "check-suite lookup failed"
    raw_suites = payload.get("check_suites", [])
    suites = []
    if isinstance(raw_suites, list):
        for row in raw_suites:
            if not isinstance(row, dict):
                continue
            app = row.get("app")
            app_slug = app.get("slug") if isinstance(app, dict) else None
            suites.append(
                {
                    "id": row.get("id"),
                    "app": app_slug,
                    "status": row.get("status"),
                    "conclusion": row.get("conclusion"),
                    "latest_check_runs_count": row.get("latest_check_runs_count"),
                    "url": row.get("url"),
                    "check_runs_url": row.get("check_runs_url"),
                    "created_at": row.get("created_at"),
                    "updated_at": row.get("updated_at"),
                }
            )
    total_count = payload.get("total_count")
    return {
        "available": True,
        "total_count": total_count if isinstance(total_count, int) else len(suites),
        "suites": suites,
    }, None


def _github_actions_check_suite_blocker(check_suites: dict[str, Any]) -> bool:
    suites = check_suites.get("suites", [])
    if not isinstance(suites, list):
        return False
    github_actions_suites = [suite for suite in suites if isinstance(suite, dict) and suite.get("app") == "github-actions"]
    return bool(github_actions_suites) and all(
        suite.get("status") == "completed"
        and suite.get("conclusion") == "startup_failure"
        and suite.get("latest_check_runs_count") == 0
        for suite in github_actions_suites
    )


def _github_actions_check_suite_counts(check_suites: dict[str, Any]) -> dict[str, int]:
    suites = check_suites.get("suites", [])
    if not isinstance(suites, list):
        suites = []
    github_actions_suites = [suite for suite in suites if isinstance(suite, dict) and suite.get("app") == "github-actions"]
    zero_check_run_startup_failures = [
        suite
        for suite in github_actions_suites
        if suite.get("status") == "completed"
        and suite.get("conclusion") == "startup_failure"
        and suite.get("latest_check_runs_count") == 0
    ]
    queued_external_suites = [
        suite
        for suite in suites
        if isinstance(suite, dict) and suite.get("app") != "github-actions" and suite.get("status") == "queued"
    ]
    return {
        "total": len(suites),
        "github_actions": len(github_actions_suites),
        "github_actions_zero_check_run_startup_failures": len(zero_check_run_startup_failures),
        "queued_external": len(queued_external_suites),
    }


def _run_summary(latest: dict[str, Any] | None, jobs_count: int | None = None) -> dict[str, Any] | None:
    if latest is None:
        return None
    return {
        "database_id": latest.get("databaseId"),
        "status": latest.get("status"),
        "conclusion": latest.get("conclusion"),
        "head_sha": latest.get("headSha"),
        "url": latest.get("url"),
        "jobs_count": jobs_count,
    }


def _run_evidence(latest: dict[str, Any]) -> str:
    parts = []
    if latest.get("databaseId"):
        parts.append(f"run_id={latest.get('databaseId')}")
    if latest.get("url"):
        parts.append(f"url={latest.get('url')}")
    return " ".join(parts)


def _classify_latest_run(
    *,
    name: str,
    latest: dict[str, Any] | None,
    error: str | None,
    head_sha: str | None,
    jobs_count: int | None,
) -> dict[str, str]:
    if latest is None:
        return _certification_gate(name, "WARN", error or "latest workflow run unavailable")
    run_head = latest.get("headSha")
    status = latest.get("status")
    conclusion = latest.get("conclusion")
    jobs_detail = f" jobs={jobs_count}" if jobs_count is not None else ""
    run_evidence = _run_evidence(latest)
    evidence_detail = f" {run_evidence}" if run_evidence else ""
    if head_sha and run_head != head_sha:
        return _certification_gate(name, "FAIL", f"latest {run_head} does not match HEAD {head_sha}{jobs_detail}{evidence_detail}")
    if status == "completed" and conclusion == "success":
        return _certification_gate(name, "PASS", f"success {run_head}{jobs_detail}{evidence_detail}")
    if status == "completed":
        return _certification_gate(name, "FAIL", f"{status} {conclusion or 'unknown'} {run_head}{jobs_detail}{evidence_detail}")
    return _certification_gate(name, "WARN", f"{status} {conclusion or 'pending'} {run_head}{jobs_detail}{evidence_detail}")


def _classify_startup_probe(
    *,
    ci_latest: dict[str, Any] | None,
    ci_jobs_count: int | None,
    probe_latest: dict[str, Any] | None,
    probe_error: str | None,
    head_sha: str | None,
    probe_jobs_count: int | None,
) -> dict[str, str]:
    exact_head_ci_passed = bool(
        head_sha
        and ci_latest
        and ci_latest.get("headSha") == head_sha
        and ci_latest.get("status") == "completed"
        and ci_latest.get("conclusion") == "success"
        and isinstance(ci_jobs_count, int)
        and ci_jobs_count > 0
    )
    if exact_head_ci_passed:
        probe_evidence = _run_evidence(probe_latest) if probe_latest else ""
        suffix = f"; latest_probe {probe_evidence}" if probe_evidence else ""
        return _certification_gate(
            "startup_probe",
            "PASS",
            f"NOT_REQUIRED exact-head CI passed with jobs={ci_jobs_count}{suffix}",
        )
    return _classify_latest_run(
        name="startup_probe",
        latest=probe_latest,
        error=probe_error,
        head_sha=head_sha,
        jobs_count=probe_jobs_count,
    )


def _github_actions_support_summary(
    *,
    status: str,
    repo: str,
    branch: str | None,
    head_sha: str | None,
    runs: dict[str, Any],
    check_suites: dict[str, Any],
    startup_blocker: dict[str, Any],
    branch_protection: dict[str, Any],
    actions_permissions: dict[str, Any],
    workflow_permissions: dict[str, Any],
    billing: dict[str, Any],
    next_actions: list[str],
    current_head_startup_runs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    ci_run = runs.get("ci") if isinstance(runs.get("ci"), dict) else {}
    startup_probe_run = runs.get("startup_probe") if isinstance(runs.get("startup_probe"), dict) else {}
    current_head_startup_runs = current_head_startup_runs or []
    current_head_startup_run_ids = [
        row.get("database_id")
        for row in current_head_startup_runs
        if row.get("database_id")
    ]
    return {
        "status": status,
        "repo": repo,
        "branch": branch,
        "head_sha": head_sha,
        "classification": "HOSTED_STARTUP_BEFORE_JOBS"
        if startup_blocker.get("isolated_before_jobs") or current_head_startup_run_ids
        else "HOSTED_GOVERNANCE_REVIEW",
        "ci_run_id": ci_run.get("database_id"),
        "ci_run_url": ci_run.get("url"),
        "ci_jobs_count": ci_run.get("jobs_count"),
        "startup_probe_run_id": startup_probe_run.get("database_id"),
        "startup_probe_run_url": startup_probe_run.get("url"),
        "startup_probe_jobs_count": startup_probe_run.get("jobs_count"),
        "current_head_startup_runs": current_head_startup_runs,
        "current_head_startup_run_ids": current_head_startup_run_ids,
        "check_suite_counts": _github_actions_check_suite_counts(check_suites),
        "branch_protection_available": branch_protection.get("available"),
        "branch_protection_error": branch_protection.get("error"),
        "actions_permissions_available": actions_permissions.get("available"),
        "actions_enabled": actions_permissions.get("enabled"),
        "allowed_actions": actions_permissions.get("allowed_actions"),
        "workflow_permissions_available": workflow_permissions.get("available"),
        "default_workflow_permissions": workflow_permissions.get("default_workflow_permissions"),
        "billing_available": billing.get("available"),
        "billing_error": billing.get("error"),
        "billing_required_scope": billing.get("required_scope"),
        "suspected_causes": startup_blocker.get("suspected_causes", []),
        "next_actions": next_actions,
    }


def build_github_actions_diagnostic_status(
    cfg: Settings,
    *,
    workflow_name: str = "CI",
    probe_workflow_name: str = "CI Startup Probe",
) -> dict[str, Any]:
    head_ok, head_sha = _cli._git_output(cfg, ["rev-parse", "HEAD"])
    branch_ok, branch = _git_branch_for_head(cfg, head_sha if head_ok else None)
    remote_ok, remote_url = _cli._git_output(cfg, ["remote", "get-url", "origin"])
    repo = _github_repo_from_origin(remote_url if remote_ok else None)
    checks: list[dict[str, str]] = []
    next_actions: list[str] = []

    if not repo:
        checks.append(_certification_gate("github_repo", "FAIL", "origin is not a github.com repository"))
        return {
            "status": "GITHUB_ACTIONS_DIAGNOSTIC_FAIL",
            "repo": None,
            "branch": branch if branch_ok else None,
            "head_sha": head_sha if head_ok else None,
            "checks": checks,
            "workflows": {},
            "next_actions": ["Configure origin to a GitHub repository before running hosted governance diagnostics."],
        }
    checks.append(_certification_gate("github_repo", "PASS", repo))

    actions_ok, actions_payload, actions_error = _cli._gh_json(cfg, ["api", f"repos/{repo}/actions/permissions"])
    actions_permissions: dict[str, Any] = {"available": actions_ok}
    if actions_ok and isinstance(actions_payload, dict):
        enabled = actions_payload.get("enabled") is True
        allowed_actions = actions_payload.get("allowed_actions")
        actions_permissions.update(
            {
                "enabled": enabled,
                "allowed_actions": allowed_actions,
                "sha_pinning_required": actions_payload.get("sha_pinning_required"),
            }
        )
        checks.append(_certification_gate("actions_enabled", "PASS" if enabled else "FAIL", f"enabled={enabled} allowed_actions={allowed_actions}"))
        if not enabled:
            next_actions.append("Enable GitHub Actions in repository Settings -> Actions -> General.")
    else:
        actions_permissions["error"] = actions_error
        checks.append(_certification_gate("actions_enabled", "WARN", actions_error or "actions permission lookup failed"))

    token_ok, token_payload, token_error = _cli._gh_json(cfg, ["api", f"repos/{repo}/actions/permissions/workflow"])
    workflow_permissions: dict[str, Any] = {"available": token_ok}
    if token_ok and isinstance(token_payload, dict):
        default_permissions = token_payload.get("default_workflow_permissions")
        workflow_permissions.update(
            {
                "default_workflow_permissions": default_permissions,
                "can_approve_pull_request_reviews": token_payload.get("can_approve_pull_request_reviews"),
            }
        )
        checks.append(_certification_gate("workflow_token_permissions", "PASS", f"default_workflow_permissions={default_permissions}"))
    else:
        workflow_permissions["error"] = token_error
        checks.append(_certification_gate("workflow_token_permissions", "WARN", token_error or "workflow token permission lookup failed"))

    branch_protection: dict[str, Any] = {"available": False}
    branch_protection_error_for_blocker: str | None = None
    if not branch_ok:
        branch_protection["error"] = "branch unavailable"
        branch_protection_error_for_blocker = "branch unavailable"
        checks.append(_certification_gate("branch_protection_api", "WARN", "branch unavailable"))
    else:
        protection_ok, protection_payload, protection_error = _cli._gh_json(cfg, ["api", f"repos/{repo}/branches/{branch}/protection"])
        branch_protection["available"] = protection_ok
        if protection_ok and isinstance(protection_payload, dict):
            branch_protection["required_status_checks"] = protection_payload.get("required_status_checks")
            checks.append(_certification_gate("branch_protection_api", "PASS", "branch protection endpoint readable"))
        else:
            branch_protection["error"] = protection_error
            branch_protection_error_for_blocker = protection_error
            checks.append(_certification_gate("branch_protection_api", "WARN", protection_error or "branch protection endpoint unavailable"))
            if protection_error and ("Upgrade to GitHub Pro" in protection_error or "make this repository public" in protection_error):
                next_actions.append("Upgrade GitHub plan or make the repository public before enforcing private-repo branch protection.")

    runners_ok, runners_payload, runners_error = _cli._gh_json(cfg, ["api", f"repos/{repo}/actions/runners"])
    runner_inventory: dict[str, Any] = {"available": runners_ok}
    self_hosted_runner_count: int | None = None
    if runners_ok and isinstance(runners_payload, dict):
        total_count = runners_payload.get("total_count")
        self_hosted_runner_count = total_count if isinstance(total_count, int) else None
        runner_inventory["self_hosted_total_count"] = total_count
        checks.append(
            _certification_gate(
                "self_hosted_runner_inventory",
                "PASS",
                f"self_hosted_total_count={total_count}; ubuntu-latest uses GitHub-hosted runner capacity",
            )
        )
    else:
        runner_inventory["error"] = runners_error
        checks.append(_certification_gate("self_hosted_runner_inventory", "WARN", runners_error or "runner inventory lookup failed"))

    workflows_ok, workflows_payload, workflows_error = _cli._gh_json(cfg, ["api", f"repos/{repo}/actions/workflows"])
    workflows: dict[str, Any] = {}
    if workflows_ok and isinstance(workflows_payload, dict):
        workflow_rows = workflows_payload.get("workflows", [])
        if isinstance(workflow_rows, list):
            for row in workflow_rows:
                if isinstance(row, dict):
                    workflows[str(row.get("name"))] = {
                        "id": row.get("id"),
                        "name": row.get("name"),
                        "path": row.get("path"),
                        "state": row.get("state"),
                    }
        for expected in [workflow_name, probe_workflow_name]:
            row = workflows.get(expected)
            if row and row.get("state") == "active":
                checks.append(_certification_gate(f"workflow_registered:{expected}", "PASS", f"{row.get('path')} active"))
            else:
                checks.append(_certification_gate(f"workflow_registered:{expected}", "WARN", "workflow not registered active"))
    else:
        checks.append(_certification_gate("workflow_registry", "WARN", workflows_error or "workflow registry lookup failed"))

    ci_latest, ci_error = _latest_workflow_run(cfg, repo=repo, workflow_name=workflow_name, branch=branch if branch_ok else None)
    ci_jobs_count, ci_jobs_error = _workflow_run_jobs_count(cfg, repo=repo, run_id=ci_latest.get("databaseId") if ci_latest else None)
    if ci_jobs_error and ci_latest:
        checks.append(_certification_gate("ci_jobs_lookup", "WARN", ci_jobs_error))
    checks.append(
        _classify_latest_run(
            name="latest_ci",
            latest=ci_latest,
            error=ci_error,
            head_sha=head_sha if head_ok else None,
            jobs_count=ci_jobs_count,
        )
    )

    probe_latest, probe_error = _latest_workflow_run(
        cfg,
        repo=repo,
        workflow_name=probe_workflow_name,
        branch=branch if branch_ok else None,
    )
    probe_jobs_count, probe_jobs_error = _workflow_run_jobs_count(cfg, repo=repo, run_id=probe_latest.get("databaseId") if probe_latest else None)
    if probe_jobs_error and probe_latest:
        checks.append(_certification_gate("probe_jobs_lookup", "WARN", probe_jobs_error))
    checks.append(
        _classify_startup_probe(
            ci_latest=ci_latest,
            ci_jobs_count=ci_jobs_count,
            probe_latest=probe_latest,
            probe_error=probe_error,
            head_sha=head_sha if head_ok else None,
            probe_jobs_count=probe_jobs_count,
        )
    )

    current_head_startup_runs, current_head_startup_error = _current_head_startup_failure_runs(
        cfg,
        repo=repo,
        branch=branch if branch_ok else None,
        head_sha=head_sha if head_ok else None,
    )
    before_job_run_ids = [
        run.get("database_id")
        for run in current_head_startup_runs
        if run.get("startup_layer") == "before_jobs" and run.get("database_id")
    ]
    if before_job_run_ids:
        checks.append(
            _certification_gate(
                "current_head_push_startup",
                "FAIL",
                f"current HEAD push startup_failure before jobs run_ids={','.join(str(run_id) for run_id in before_job_run_ids)}",
            )
        )
        next_actions.append(f"Inspect current-head push startup run {before_job_run_ids[0]}.")
    elif current_head_startup_error:
        checks.append(_certification_gate("current_head_push_startup", "WARN", current_head_startup_error))

    check_suites, check_suites_error = _commit_check_suites(cfg, repo=repo, head_sha=head_sha if head_ok else None)
    if check_suites_error:
        checks.append(_certification_gate("check_suites_lookup", "WARN", check_suites_error))
    else:
        checks.append(
            _certification_gate(
                "check_suites_lookup",
                "PASS",
                f"total_count={check_suites.get('total_count')}",
            )
        )
    if _github_actions_check_suite_blocker(check_suites):
        checks.append(
            _certification_gate(
                "github_actions_check_suites_before_runs",
                "FAIL",
                "GitHub Actions check suites completed startup_failure with latest_check_runs_count=0",
            )
        )

    owner = repo.split("/", 1)[0]
    billing_ok, billing_payload, billing_error = _cli._gh_json(cfg, ["api", f"users/{owner}/settings/billing/actions"])
    billing: dict[str, Any] = {"available": billing_ok}
    if billing_ok and isinstance(billing_payload, dict):
        billing.update(billing_payload)
        checks.append(_certification_gate("actions_billing", "PASS", "billing endpoint readable"))
    else:
        required_scope = _gh_error_required_scope(billing_error)
        billing["error"] = billing_error
        if required_scope:
            billing["required_scope"] = required_scope
        billing_detail = billing_error or "billing endpoint unavailable"
        if required_scope and f'needs the "{required_scope}" scope' not in billing_detail and f"requires {required_scope} scope" not in billing_detail:
            billing_detail = f"{billing_detail}; requires {required_scope} scope"
        checks.append(_certification_gate("actions_billing", "WARN", billing_detail))
        if required_scope:
            next_actions.append(f"Run `gh auth refresh -h github.com -s {required_scope}` and inspect GitHub Actions billing/minutes.")
        else:
            next_actions.append("Inspect GitHub Actions billing/minutes from account settings.")

    startup_blocker = _github_startup_blocker(
        ci_latest=ci_latest,
        ci_jobs_count=ci_jobs_count,
        probe_latest=probe_latest,
        probe_jobs_count=probe_jobs_count,
        branch_protection_error=branch_protection_error_for_blocker,
        billing_error=billing_error,
        self_hosted_runner_count=self_hosted_runner_count,
    )
    if (
        ci_latest
        and probe_latest
        and ci_latest.get("status") == "completed"
        and probe_latest.get("status") == "completed"
        and ci_latest.get("conclusion") == "startup_failure"
        and probe_latest.get("conclusion") == "startup_failure"
        and _run_failed_before_jobs(ci_latest, ci_jobs_count)
        and _run_failed_before_jobs(probe_latest, probe_jobs_count)
    ):
        checks.append(
            _certification_gate(
                "startup_layer_isolated",
                "FAIL",
                "CI and startup probe both failed before jobs; inspect account billing, spending limit, and runner availability",
            )
        )
        next_actions.append("Inspect repository Settings -> Actions -> General and Settings -> Actions -> Runners.")
    next_actions.extend(startup_blocker["next_actions"])

    failed = [check for check in checks if check["status"] == "FAIL"]
    warned = [check for check in checks if check["status"] == "WARN"]
    status = "GITHUB_ACTIONS_DIAGNOSTIC_FAIL" if failed else "GITHUB_ACTIONS_DIAGNOSTIC_WARN" if warned else "GITHUB_ACTIONS_DIAGNOSTIC_OK"
    runs = {
        "ci": _run_summary(ci_latest, ci_jobs_count),
        "startup_probe": _run_summary(probe_latest, probe_jobs_count),
    }
    next_actions = sorted(set(next_actions))
    support_summary = _github_actions_support_summary(
        status=status,
        repo=repo,
        branch=branch if branch_ok else None,
        head_sha=head_sha if head_ok else None,
        runs=runs,
        check_suites=check_suites,
        startup_blocker=startup_blocker,
        branch_protection=branch_protection,
        actions_permissions=actions_permissions,
        workflow_permissions=workflow_permissions,
        billing=billing,
        next_actions=next_actions,
        current_head_startup_runs=current_head_startup_runs,
    )
    return {
        "status": status,
        "repo": repo,
        "branch": branch if branch_ok else None,
        "head_sha": head_sha if head_ok else None,
        "checks": checks,
        "actions_permissions": actions_permissions,
        "workflow_permissions": workflow_permissions,
        "branch_protection": branch_protection,
        "runner_inventory": runner_inventory,
        "check_suites": check_suites,
        "startup_blocker": startup_blocker,
        "workflows": workflows,
        "runs": runs,
        "current_head_startup_runs": current_head_startup_runs,
        "billing": billing,
        "support_summary": support_summary,
        "next_actions": next_actions,
    }


def _gate_by_name(gates: list[dict[str, str]], name: str) -> dict[str, str] | None:
    return next((gate for gate in gates if gate.get("name") == name), None)


def _requirement_status(audit: dict[str, Any], requirement_id: str) -> str | None:
    for row in audit.get("requirements", []):
        if isinstance(row, dict) and row.get("requirement_id") == requirement_id:
            status = row.get("status")
            return status if isinstance(status, str) else None
    return None


def _release_state(state: str, status: str, evidence: str, next_step: str) -> dict[str, str]:
    return {
        "state": state,
        "status": status,
        "evidence": evidence,
        "next_step": next_step,
    }


def _receipt_state(receipt: dict[str, Any] | None, ok_status: str) -> tuple[str, str]:
    if receipt is None:
        return "UNVERIFIED", "No exact-HEAD receipt found."
    receipt_status = str(receipt.get("status"))
    evidence = f"receipt={receipt.get('created_utc')} status={receipt_status}"
    if receipt_status == ok_status:
        return "PASS", evidence
    return "FAIL", evidence


def build_release_state_report(
    cfg: Settings,
    *,
    include_github: bool = False,
    github_workflow: str = "CI",
) -> dict[str, Any]:
    audit = _cli.build_product_audit(cfg)
    package = _cli.build_package_status(cfg.project_root)
    certification = _cli.build_certification_status(
        cfg,
        include_github=include_github,
        github_workflow=github_workflow,
    )
    gates = certification.get("gates", [])
    gate_rows = [gate for gate in gates if isinstance(gate, dict)]

    git_repository = _gate_by_name(gate_rows, "git_repository")
    worktree_clean = _gate_by_name(gate_rows, "worktree_clean")
    upstream = _gate_by_name(gate_rows, "upstream")
    github_gate_names = {
        "github_branch",
        "github_branch_protection",
        "github_branch_protection_api",
        "github_ci_jobs_lookup",
        "github_hosted_runner_startup",
        "github_latest_ci",
        "github_tag_binding",
    }

    package_not_failed = package.get("status") != "PACKAGE_FAIL"
    head_sha = certification.get("git", {}).get("head_sha") if isinstance(certification.get("git"), dict) else None
    local_release_receipt = load_release_receipt(cfg.project_root, receipt_type="local_release", head_sha=head_sha)
    fresh_clone_receipt = load_release_receipt(cfg.project_root, receipt_type="fresh_clone", head_sha=head_sha)
    source_artifact_receipt = load_release_receipt(cfg.project_root, receipt_type="source_artifact", head_sha=head_sha)
    python_dist_receipt = load_release_receipt(cfg.project_root, receipt_type="python_dist", head_sha=head_sha)
    operator_workflow_receipt = load_release_receipt(cfg.project_root, receipt_type="operator_workflow", head_sha=head_sha)
    answer_trace_quality_receipt = load_release_receipt(
        cfg.project_root,
        receipt_type="answer_trace_quality",
        head_sha=head_sha,
    )
    retrieval_quality_receipt = load_release_receipt(
        cfg.project_root,
        receipt_type="retrieval_quality",
        head_sha=head_sha,
    )
    gis_quality_receipt = load_release_receipt(
        cfg.project_root,
        receipt_type="gis_quality",
        head_sha=head_sha,
    )
    local_release_status, local_release_evidence = _receipt_state(local_release_receipt, "CERTIFY_RELEASE_OK")
    fresh_clone_status, fresh_clone_evidence = _receipt_state(fresh_clone_receipt, "FRESH_CLONE_CERT_OK")
    source_artifact_status, source_artifact_evidence = _receipt_state(source_artifact_receipt, "SOURCE_ARTIFACT_CERT_OK")
    python_dist_status, python_dist_evidence = _receipt_state(python_dist_receipt, "PYTHON_DIST_CERT_OK")
    operator_workflow_status, operator_workflow_evidence = _receipt_state(
        operator_workflow_receipt,
        "OPERATOR_WORKFLOW_CERT_OK",
    )
    answer_trace_quality_status, answer_trace_quality_evidence = _receipt_state(
        answer_trace_quality_receipt,
        "ANSWER_TRACE_QUALITY_CERT_OK",
    )
    retrieval_quality_status, retrieval_quality_evidence = _receipt_state(
        retrieval_quality_receipt,
        "RETRIEVAL_QUALITY_CERT_OK",
    )
    gis_quality_status, gis_quality_evidence = _receipt_state(
        gis_quality_receipt,
        "GIS_QUALITY_CERT_OK",
    )
    canonical_local_pass = (
        git_repository is not None
        and git_repository.get("status") == "PASS"
        and worktree_clean is not None
        and worktree_clean.get("status") == "PASS"
        and upstream is not None
        and upstream.get("status") == "PASS"
        and package_not_failed
    )
    source_artifact_pass = _requirement_status(audit, "source_artifact_packaging") == "PASS"
    source_artifact_certified = source_artifact_status == "PASS"
    github_requirement_open = _requirement_status(audit, "github_release_governance") == "OPEN"
    github_gate_blockers = [gate for gate in gate_rows if gate.get("name") in github_gate_names and gate.get("status") != "PASS"]
    github_open = include_github and (github_requirement_open or bool(github_gate_blockers))
    source_artifact_open = include_github and not source_artifact_certified
    answer_trace_quality_certified = answer_trace_quality_status == "PASS"
    answer_trace_quality_open = include_github and not answer_trace_quality_certified
    retrieval_quality_certified = retrieval_quality_status == "PASS"
    retrieval_quality_open = include_github and not retrieval_quality_certified
    gis_quality_certified = gis_quality_status == "PASS"
    gis_quality_open = include_github and not gis_quality_certified
    operator_workflow_certified = operator_workflow_status == "PASS"
    operator_workflow_open = include_github and not operator_workflow_certified
    governed_ready = (
        include_github
        and certification.get("status") == "CERTIFICATION_READY"
        and source_artifact_certified
        and answer_trace_quality_certified
        and retrieval_quality_certified
        and gis_quality_certified
        and operator_workflow_certified
    )

    highest_local_state = "CANONICAL_LOCAL" if canonical_local_pass else "PROTOTYPE"
    if governed_ready:
        current_state = "GOVERNED_RELEASE_READY"
    elif github_open:
        current_state = "GITHUB_GOVERNANCE_OPEN"
    elif source_artifact_open:
        current_state = "SOURCE_ARTIFACT_CERTIFICATION_OPEN"
    elif answer_trace_quality_open:
        current_state = "ANSWER_TRACE_QUALITY_CERTIFICATION_OPEN"
    elif retrieval_quality_open:
        current_state = "RETRIEVAL_QUALITY_CERTIFICATION_OPEN"
    elif gis_quality_open:
        current_state = "GIS_QUALITY_CERTIFICATION_OPEN"
    elif operator_workflow_open:
        current_state = "OPERATOR_WORKFLOW_CERTIFICATION_OPEN"
    else:
        current_state = highest_local_state

    states = [
        _release_state(
            "CANONICAL_LOCAL",
            "PASS" if canonical_local_pass else "OPEN",
            (
                "git repository, clean worktree, upstream, and package inputs are present"
                if canonical_local_pass
                else "one or more canonical local gates are missing or failing"
            ),
            "Repair local Git/package gates before release certification." if not canonical_local_pass else "Keep local canonical state clean.",
        ),
        _release_state(
            "LOCAL_RELEASE_CERTIFIED",
            local_release_status,
            local_release_evidence,
            "Run python3 scripts/certify_release.py on the exact current HEAD.",
        ),
        _release_state(
            "FRESH_CLONE_CERTIFIED",
            fresh_clone_status,
            fresh_clone_evidence,
            f"Run python3 scripts/certify_fresh_clone.py --ref {head_sha or 'main'}.",
        ),
        _release_state(
            "SOURCE_ARTIFACT_PACKAGING",
            "PASS" if source_artifact_pass and package_not_failed else "OPEN",
            str(package.get("status")),
            "Run mucaro package build --format text from a clean worktree.",
        ),
        _release_state(
            "SOURCE_ARTIFACT_CERTIFIED",
            source_artifact_status,
            source_artifact_evidence,
            "Run python3 scripts/certify_source_artifact.py data/exports/packages/MANIFEST.json.",
        ),
        _release_state(
            "PYTHON_DIST_CERTIFIED",
            python_dist_status,
            python_dist_evidence,
            "Run python3 scripts/certify_python_distribution.py.",
        ),
        _release_state(
            "ANSWER_TRACE_QUALITY_CERTIFIED",
            answer_trace_quality_status,
            answer_trace_quality_evidence,
            "Run python3 scripts/certify_answer_trace_quality.py.",
        ),
        _release_state(
            "RETRIEVAL_QUALITY_CERTIFIED",
            retrieval_quality_status,
            retrieval_quality_evidence,
            "Run python3 scripts/certify_retrieval_quality.py.",
        ),
        _release_state(
            "GIS_QUALITY_CERTIFIED",
            gis_quality_status,
            gis_quality_evidence,
            "Run python3 scripts/certify_gis_quality.py.",
        ),
        _release_state(
            "OPERATOR_WORKFLOW_CERTIFIED",
            operator_workflow_status,
            operator_workflow_evidence,
            "Run python3 scripts/certify_operator_workflow.py.",
        ),
        _release_state(
            "GITHUB_GOVERNANCE_OPEN",
            "OPEN" if github_open else "UNVERIFIED" if not include_github else "PASS",
            (
                "; ".join(f"{gate.get('name')}={gate.get('status')}:{gate.get('detail')}" for gate in github_gate_blockers)
                if github_gate_blockers
                else "GitHub checks were not requested." if not include_github else "GitHub governance gates passed."
            ),
            "Run mucaro release state --include-github after hosted CI, branch protection, and tag binding are ready.",
        ),
        _release_state(
            "GOVERNED_RELEASE_READY",
            "PASS" if governed_ready else "OPEN",
            str(certification.get("status")),
            "Do not tag until mucaro certify status --include-github reports CERTIFICATION_READY.",
        ),
        _release_state(
            "PRODUCTION_READY",
            "OPEN",
            "Production readiness also needs additional provider validation, larger-corpus retrieval evidence, packaging distribution, and sustained user workflow validation.",
            "Continue development beyond the governed local-first release baseline.",
        ),
    ]

    next_commands = [
        "python3 scripts/certify_release.py",
        f"python3 scripts/certify_fresh_clone.py --ref {certification.get('git', {}).get('head_sha') or 'main'}",
        "python3 scripts/certify_source_artifact.py data/exports/packages/MANIFEST.json",
        "python3 scripts/certify_python_distribution.py",
        "python3 scripts/certify_answer_trace_quality.py",
        "python3 scripts/certify_retrieval_quality.py",
        "python3 scripts/certify_gis_quality.py",
        "python3 scripts/certify_operator_workflow.py",
    ]
    if not include_github:
        next_commands.insert(0, "mucaro release state --include-github --format text")
    if github_open:
        next_commands.extend(
            [
                "mucaro certify github-actions --format text",
                "gh auth refresh -h github.com -s user",
            ]
        )

    return {
        "status": "RELEASE_STATE_READY" if governed_ready else "RELEASE_STATE_OPEN",
        "current_state": current_state,
        "highest_local_state": highest_local_state,
        "include_github": include_github,
        "version": package_version(),
        "project_root": str(cfg.project_root),
        "git": certification.get("git"),
        "receipts": {
            "local_release": local_release_receipt,
            "fresh_clone": fresh_clone_receipt,
            "source_artifact": source_artifact_receipt,
            "python_dist": python_dist_receipt,
            "operator_workflow": operator_workflow_receipt,
            "answer_trace_quality": answer_trace_quality_receipt,
            "retrieval_quality": retrieval_quality_receipt,
            "gis_quality": gis_quality_receipt,
        },
        "product_audit_status": audit.get("status"),
        "package_status": package.get("status"),
        "certification_status": certification.get("status"),
        "states": states,
        "next_commands": sorted(set(next_commands)),
    }
