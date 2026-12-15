"""`mucaro` commands: Packaging, distribution manifests and installers.

Moved verbatim from backend/app/cli.py, which re-exports every name here. Names tests patch on cli are read as _cli.<name>."""
from __future__ import annotations

import argparse

from .. import cli as _cli
from ..cli import (
    emit_error,
    emit_payload,
)
from ..config import Settings
from ..macos_app_store import build_macos_app_store_readiness
from ..packaging import (
    build_macos_app_bundle,
    build_release_artifacts,
    verify_macos_app_bundle,
    verify_release_artifact,
)
from ..portable_install import PortableInstallError, install_portable_macos_app, rollback_portable_macos_app
from ..portable_runtime import PortableRuntimeError, verify_portable_macos_app
from ..portable_runtime_source import PortableRuntimeSourceError


def run_package_status(args: argparse.Namespace, cfg: Settings) -> int:
    report = _cli.build_package_status(cfg.project_root)
    emit_payload(report, args.format)
    if report["status"] == "PACKAGE_FAIL":
        return 2
    if args.strict and report["status"] != "PACKAGE_READY":
        return 2
    return 0


def run_package_build(args: argparse.Namespace, cfg: Settings) -> int:
    report = build_release_artifacts(cfg.project_root, output_dir=args.output_dir, allow_dirty=args.allow_dirty)
    emit_payload(report, args.format)
    return 0 if report["status"] == "PACKAGE_ARTIFACT_READY" else 2


def run_package_verify(args: argparse.Namespace, cfg: Settings) -> int:
    report = verify_release_artifact(args.manifest, root=cfg.project_root, require_current_head=args.require_current_head)
    emit_payload(report, args.format)
    return 0 if report["status"] == "PACKAGE_ARTIFACT_VERIFIED" else 2


def run_package_macos_app(args: argparse.Namespace, cfg: Settings) -> int:
    if args.verify is not None:
        report = verify_macos_app_bundle(args.verify, root=cfg.project_root)
        emit_payload(report, args.format)
        return 0 if report["status"] == "MACOS_APP_BUNDLE_VERIFIED" else 2
    report = build_macos_app_bundle(
        cfg.project_root,
        output_dir=args.output_dir,
        python_executable=args.python_executable,
    )
    emit_payload(report, args.format)
    return 0 if report["status"] == "MACOS_APP_BUNDLE_READY" else 2


def run_package_app_store_audit(args: argparse.Namespace, cfg: Settings) -> int:
    report = build_macos_app_store_readiness(cfg.project_root, app_path=args.app)
    emit_payload(report, args.format)
    if report["status"] == "MAC_APP_STORE_READINESS_FAIL":
        return 2
    if args.strict:
        return 2
    return 0


def run_package_portable_runtime(args: argparse.Namespace, cfg: Settings) -> int:
    manifest = args.manifest or (cfg.project_root / "packaging" / "runtime" / "macos-x86_64.json")
    try:
        if args.inspect_archive is not None:
            conflicting = [
                name
                for name, value in (
                    ("--manifest", args.manifest),
                    ("--archive", args.archive),
                    ("--output-dir", args.output_dir),
                    ("--verify", args.verify),
                )
                if value is not None
            ]
            if conflicting:
                emit_error(
                    "ERROR_PORTABLE_RUNTIME_MODE_CONFLICT",
                    "--inspect-archive cannot be combined with " + ",".join(conflicting),
                    args.format,
                )
                return 2
            inspect_kwargs: dict[str, int] = {}
            if args.max_members is not None:
                inspect_kwargs["max_members"] = args.max_members
            if args.max_regular_bytes is not None:
                inspect_kwargs["max_regular_bytes"] = args.max_regular_bytes
            report = {
                "status": "PORTABLE_RUNTIME_ARCHIVE_INSPECTED",
                **_cli.inspect_runtime_archive(args.inspect_archive, **inspect_kwargs),
            }
        elif args.max_members is not None or args.max_regular_bytes is not None:
            emit_error(
                "ERROR_PORTABLE_RUNTIME_MODE_CONFLICT",
                "--max-members and --max-regular-bytes require --inspect-archive",
                args.format,
            )
            return 2
        elif args.verify is not None:
            report = _cli.verify_materialized_runtime(cfg.project_root, args.verify, manifest)
        else:
            default_runtime_name = "macos-x86_64" if args.manifest is None else manifest.stem
            output_dir = args.output_dir or (cfg.export_dir / "portable_runtimes" / default_runtime_name)
            report = _cli.materialize_portable_runtime(
                cfg.project_root,
                manifest,
                output_dir,
                archive_path=args.archive,
            )
    except PortableRuntimeSourceError as exc:
        emit_error(exc.status, exc.detail, args.format)
        return 2
    emit_payload(report, args.format)
    return 0 if report["status"] in {"PORTABLE_RUNTIME_VERIFIED", "PORTABLE_RUNTIME_ARCHIVE_INSPECTED"} else 2


def run_package_portable_macos_app(args: argparse.Namespace, cfg: Settings) -> int:
    try:
        if args.verify is not None:
            report = verify_portable_macos_app(args.verify, expected_head=args.expected_head)
        else:
            if args.runtime_dir is None:
                emit_error("ERROR_PORTABLE_RUNTIME_REQUIRED", "--runtime-dir is required when building.", args.format)
                return 2
            output_dir = args.output_dir or (cfg.export_dir / "portable_apps")
            runtime_manifest = args.runtime_manifest or (
                cfg.project_root / "packaging" / "runtime" / "macos-x86_64.json"
            )
            runtime_provenance = _cli.verify_materialized_runtime(
                cfg.project_root,
                args.runtime_dir,
                runtime_manifest,
            )
            if runtime_provenance["status"] != "PORTABLE_RUNTIME_VERIFIED":
                emit_error(
                    "ERROR_PORTABLE_RUNTIME_VERIFY",
                    ",".join(runtime_provenance["failed_checks"]),
                    args.format,
                )
                return 2
            report = _cli.build_portable_macos_app(
                cfg.project_root,
                args.runtime_dir,
                output_dir=output_dir,
                runtime_python=args.runtime_python,
                runtime_provenance={
                    "dependency_lock_sha256": runtime_provenance["dependency_lock_sha256"],
                    "receipt_sha256": runtime_provenance["receipt_sha256"],
                    "runtime_tree": runtime_provenance["runtime_tree"],
                    "source_manifest_sha256": runtime_provenance["source_manifest_sha256"],
                    "status": runtime_provenance["status"],
                },
            )
    except (PortableRuntimeError, PortableRuntimeSourceError) as exc:
        emit_error(exc.status, exc.detail, args.format)
        return 2
    emit_payload(report, args.format)
    return 0 if report["status"] == "PORTABLE_APP_VERIFIED" else 2


def run_package_portable_install(args: argparse.Namespace, cfg: Settings) -> int:
    del cfg
    try:
        if args.action == "rollback":
            report = rollback_portable_macos_app(
                install_root=args.install_root,
                install_name=args.install_name,
            )
        else:
            if args.source_app is None:
                emit_error("ERROR_PORTABLE_INSTALL_SOURCE_REQUIRED", "--source-app is required for install.", args.format)
                return 2
            report = install_portable_macos_app(
                args.source_app,
                install_root=args.install_root,
                install_name=args.install_name,
            )
    except PortableInstallError as exc:
        emit_error(exc.status, exc.detail, args.format)
        return 2
    emit_payload(report, args.format)
    return 0 if report["status"] in {"PORTABLE_INSTALL_OK", "PORTABLE_ROLLBACK_OK"} else 2


def run_package_distribution_manifest(args: argparse.Namespace, cfg: Settings) -> int:
    if args.verify is not None:
        report = _cli.verify_distribution_manifest(
            args.verify,
            root=cfg.project_root,
            expected_sha256=args.expected_sha256,
            require_current_head=args.require_current_head,
        )
        emit_payload(report, args.format)
        return 0 if report["status"] == "DISTRIBUTION_MANIFEST_VERIFIED" else 2

    report = _cli.build_distribution_manifest(
        cfg.project_root,
        output_path=args.output,
        save=args.save or args.output is not None,
    )
    emit_payload(report, args.format)
    return 0 if report["status"] == "DISTRIBUTION_MANIFEST_READY" else 2
