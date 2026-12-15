"""`mucaro` commands: Tools, permissions, memory and audit commands.

Moved verbatim from backend/app/cli.py, which re-exports every name here. Names tests patch on cli are read as _cli.<name>."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .. import cli as _cli
from ..cli import (
    MucaroCLIError,
    emit_error,
    emit_payload,
)
from ..config import Settings
from ..memory import (
    MemoryError,
    delete_memory_item,
    export_memory,
    list_memory_items,
    remember_memory_item,
    set_memory_enabled,
)
from ..permission_leases import (
    PermissionLeaseError,
    grant_permission_lease,
    list_permission_leases,
    revoke_permission_lease,
)
from ..permissions import (
    DirectoryPermissionError,
    check_directory_permission,
    grant_directory,
    load_directory_grants,
    revoke_directory,
)
from ..product_audit import build_product_roadmap
from ..tools import (
    ToolRuntimeError,
    approve_tool_call,
    cancel_tool_call,
    deny_tool_call,
    list_tool_audit_events,
    list_tool_calls,
    list_tools,
    request_tool_call,
    run_tool_call,
    verify_tool_audit_chain,
)


def run_audit_product(args: argparse.Namespace, cfg: Settings) -> int:
    report = _cli.build_product_audit(cfg)
    emit_payload(report, args.format)
    if args.strict and report["status"] != "PRODUCT_AUDIT_OK":
        return 2
    return 0


def run_audit_roadmap(args: argparse.Namespace, cfg: Settings) -> int:
    report = build_product_roadmap(cfg)
    emit_payload(report, args.format)
    if args.strict and report["status"] != "PRODUCT_ROADMAP_OK":
        return 2
    return 0


def run_audit_completion(args: argparse.Namespace, cfg: Settings) -> int:
    report = _cli.build_completion_audit_report(
        cfg,
        include_github=args.include_github,
        github_workflow=args.github_workflow,
        probe_workflow=args.probe_workflow,
    )
    emit_payload(report, args.format)
    if report["status"] in {"COMPLETION_AUDIT_FAIL", "COMPLETION_AUDIT_BLOCKED"}:
        return 2
    if args.strict and report["status"] != "COMPLETION_AUDIT_READY":
        return 2
    return 0


def run_tools_list(args: argparse.Namespace, cfg: Settings) -> int:
    del cfg
    emit_payload(list_tools(), args.format)
    return 0


def run_tools_requests(args: argparse.Namespace, cfg: Settings) -> int:
    emit_payload(list_tool_calls(cfg), args.format)
    return 0


def run_tools_request(args: argparse.Namespace, cfg: Settings) -> int:
    try:
        result = request_tool_call(
            args.tool_name,
            args.arguments,
            cfg=cfg,
            requested_by="cli",
            reason=args.reason,
        )
    except ToolRuntimeError as exc:
        emit_error(exc.status, exc.detail, args.format)
        return 2
    emit_payload(result, args.format)
    return 0


def run_tools_approve(args: argparse.Namespace, cfg: Settings) -> int:
    try:
        result = approve_tool_call(
            args.tool_call_id,
            cfg=cfg,
            approved_by="cli",
            reason=args.reason,
            expected_arguments_sha256=args.arguments_sha256,
        )
    except ToolRuntimeError as exc:
        emit_error(exc.status, exc.detail, args.format)
        return 2
    emit_payload(result, args.format)
    return 0


def run_tools_deny(args: argparse.Namespace, cfg: Settings) -> int:
    try:
        result = deny_tool_call(
            args.tool_call_id,
            cfg=cfg,
            denied_by="cli",
            reason=args.reason,
            expected_arguments_sha256=args.arguments_sha256,
        )
    except ToolRuntimeError as exc:
        emit_error(exc.status, exc.detail, args.format)
        return 2
    emit_payload(result, args.format)
    return 0


def run_tools_run(args: argparse.Namespace, cfg: Settings) -> int:
    try:
        result = run_tool_call(args.tool_call_id, cfg=cfg, executed_by="cli")
    except ToolRuntimeError as exc:
        emit_error(exc.status, exc.detail, args.format)
        return 2
    emit_payload(result, args.format)
    return 0


def run_tools_cancel(args: argparse.Namespace, cfg: Settings) -> int:
    try:
        result = cancel_tool_call(args.tool_call_id, cfg=cfg, cancelled_by="cli", reason=args.reason)
    except ToolRuntimeError as exc:
        emit_error(exc.status, exc.detail, args.format)
        return 2
    emit_payload(result, args.format)
    return 0


def run_tools_verify_audit(args: argparse.Namespace, cfg: Settings) -> int:
    result = verify_tool_audit_chain(cfg)
    emit_payload(result, args.format)
    return 0 if result["status"] == "TOOL_AUDIT_CHAIN_OK" else 1


def run_tools_audit(args: argparse.Namespace, cfg: Settings) -> int:
    emit_payload(list_tool_audit_events(cfg), args.format)
    return 0


def run_memory_list(args: argparse.Namespace, cfg: Settings) -> int:
    emit_payload(list_memory_items(cfg, include_disabled=not args.active_only), args.format)
    return 0


def run_memory_remember(args: argparse.Namespace, cfg: Settings) -> int:
    try:
        result = remember_memory_item(
            " ".join(args.content),
            cfg,
            kind=args.kind,
            source="cli",
            scope=args.scope,
            scope_id=args.scope_id,
        )
    except MemoryError as exc:
        emit_error(exc.status, exc.detail, args.format)
        return 2
    emit_payload(result, args.format)
    return 0


def run_memory_enable(args: argparse.Namespace, cfg: Settings) -> int:
    result = set_memory_enabled(args.memory_id, True, cfg)
    emit_payload(result, args.format)
    return 0 if result.get("status") == "MEMORY_UPDATED" else 2


def run_memory_disable(args: argparse.Namespace, cfg: Settings) -> int:
    result = set_memory_enabled(args.memory_id, False, cfg)
    emit_payload(result, args.format)
    return 0 if result.get("status") == "MEMORY_UPDATED" else 2


def run_memory_delete(args: argparse.Namespace, cfg: Settings) -> int:
    result = delete_memory_item(args.memory_id, cfg)
    emit_payload(result, args.format)
    return 0 if result.get("status") == "MEMORY_DELETE_OK" else 2


def run_memory_export(args: argparse.Namespace, cfg: Settings) -> int:
    emit_payload(export_memory(cfg), args.format)
    return 0


def run_permissions_grant(args: argparse.Namespace, cfg: Settings) -> int:
    try:
        path = Path(args.path).expanduser().resolve()
        if not args.yes:
            if not sys.stdin.isatty():
                raise MucaroCLIError(
                    "ERROR_PERMISSION_CONFIRMATION_REQUIRED",
                    f"Run `mucaro permissions grant {path} --yes` after confirming this directory should be accessible.",
                )
            print(f"Allow Mucaro AI to access files under: {path}? [y/N] ", end="", file=sys.stderr)
            if sys.stdin.readline().strip().lower() not in {"y", "yes"}:
                raise MucaroCLIError("ERROR_DIRECTORY_PERMISSION_DENIED", str(path))
        result = grant_directory(path, cfg, granted_by="cli", reason=args.reason)
    except DirectoryPermissionError as exc:
        raise MucaroCLIError(exc.status, exc.detail) from exc
    emit_payload(result, args.format)
    return 0


def run_permissions_list(args: argparse.Namespace, cfg: Settings) -> int:
    result = {"status": "DIRECTORY_PERMISSIONS_OK", "grants": load_directory_grants(cfg)}
    emit_payload(result, args.format)
    return 0


def run_permissions_check(args: argparse.Namespace, cfg: Settings) -> int:
    result = check_directory_permission(args.path, cfg)
    emit_payload(result, args.format)
    return 0 if result.get("status") == "PERMISSION_OK" else 2


def run_permissions_revoke(args: argparse.Namespace, cfg: Settings) -> int:
    try:
        result = revoke_directory(args.path, cfg)
    except DirectoryPermissionError as exc:
        raise MucaroCLIError(exc.status, exc.detail) from exc
    emit_payload(result, args.format)
    return 0


def _confirm_permission_lease(message: str, *, yes: bool, command_hint: str) -> None:
    if yes:
        return
    if not sys.stdin.isatty():
        raise MucaroCLIError(
            "ERROR_PERMISSION_CONFIRMATION_REQUIRED",
            f"{message} Re-run with --yes after reviewing the scope: {command_hint}",
        )
    print(f"{message} [y/N] ", end="", file=sys.stderr)
    if sys.stdin.readline().strip().lower() not in {"y", "yes"}:
        raise MucaroCLIError("ERROR_PERMISSION_LEASE_DENIED", "Run-scoped permission lease was not granted.")


def run_permissions_lease_list(args: argparse.Namespace, cfg: Settings) -> int:
    try:
        result = list_permission_leases(run_id=args.run_id, cfg=cfg)
    except PermissionLeaseError as exc:
        raise MucaroCLIError(exc.status, exc.detail) from exc
    emit_payload(result, args.format)
    return 0


def run_permissions_lease_grant(args: argparse.Namespace, cfg: Settings) -> int:
    description = (
        f"Grant {args.scope} permission lease for run {args.run_id}; "
        f"mutating={bool(args.allow_mutating)} network={bool(args.allow_network)} "
        f"arguments_sha256={args.arguments_sha256 or 'ANY'} "
        f"ttl={args.ttl_seconds}s max_uses={args.max_uses}?"
    )
    _confirm_permission_lease(
        description,
        yes=args.yes,
        command_hint=f"mucaro permissions lease-grant {args.run_id} --scope {args.scope} --yes",
    )
    try:
        result = grant_permission_lease(
            run_id=args.run_id,
            scope_type=args.scope,
            granted_by="cli",
            tool_names=args.tool,
            tool_prefixes=args.tool_prefix,
            workspace_root=args.workspace_root,
            arguments_sha256=args.arguments_sha256,
            allow_mutating=bool(args.allow_mutating),
            allow_network=bool(args.allow_network),
            ttl_seconds=args.ttl_seconds,
            max_uses=args.max_uses,
            cfg=cfg,
        )
    except PermissionLeaseError as exc:
        raise MucaroCLIError(exc.status, exc.detail) from exc
    emit_payload(result, args.format)
    return 0


def run_permissions_lease_revoke(args: argparse.Namespace, cfg: Settings) -> int:
    _confirm_permission_lease(
        f"Revoke permission lease {args.lease_id}?",
        yes=args.yes,
        command_hint=f"mucaro permissions lease-revoke {args.lease_id} --yes",
    )
    try:
        result = revoke_permission_lease(args.lease_id, revoked_by="cli", cfg=cfg)
    except PermissionLeaseError as exc:
        raise MucaroCLIError(exc.status, exc.detail) from exc
    emit_payload(result, args.format)
    return 0
