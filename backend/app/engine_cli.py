"""`mucaro engine` commands for the local model store (SD-015).

Kept out of cli.py, which only wires these in. `mucaro models` already means model providers, so the store lives
under `engine`.
"""
from __future__ import annotations

import argparse
import json
from typing import Any

from .config import Settings
from .model_store import MODEL_CAPABILITIES, copy_model, import_model, list_models, remove_model, show_model


def _size(count: int) -> str:
    value = float(count)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{count} B"


def _row(model: dict[str, Any]) -> str:
    flags = "" if model["complete"] else "  INCOMPLETE"
    return f"{model['ref']}\t{_size(model['size'])}\t{','.join(model['capabilities'])}\t{model['digest'][7:19]}{flags}"


def _emit(payload: dict[str, Any], output_format: str) -> None:
    if output_format == "json":
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return
    print(payload["status"])
    for model in payload.get("models", []):
        print(_row(model))
    if "model" in payload:
        print(_row(payload["model"]))
    for entry in payload.get("unreadable", []):
        print(f"UNREADABLE {entry['manifest']} {entry['status']}")
    for digest in payload.get("blobs_removed", []):
        print(f"removed {digest}")


def run_engine_import(args: argparse.Namespace, cfg: Settings) -> int:
    _emit(import_model(args.path, args.name, cfg, replace=args.replace, capabilities=args.capability or None), args.format)
    return 0


def run_engine_list(args: argparse.Namespace, cfg: Settings) -> int:
    _emit(list_models(cfg), args.format)
    return 0


def run_engine_show(args: argparse.Namespace, cfg: Settings) -> int:
    _emit(show_model(args.model, cfg), args.format)
    return 0


def run_engine_cp(args: argparse.Namespace, cfg: Settings) -> int:
    _emit(copy_model(args.source, args.destination, cfg), args.format)
    return 0


def run_engine_rm(args: argparse.Namespace, cfg: Settings) -> int:
    _emit(remove_model(args.model, cfg), args.format)
    return 0


def register_engine_commands(subcommands: Any) -> None:
    engine = subcommands.add_parser("engine", help="Manage the local model store.")
    commands = engine.add_subparsers(dest="engine_command", required=True)

    def add(name: str, help_text: str, handler: Any) -> argparse.ArgumentParser:
        parser = commands.add_parser(name, help=help_text)
        parser.add_argument("--format", choices=["json", "text"], default="json", help="Output format.")
        parser.set_defaults(handler=handler)
        return parser

    importer = add("import", "Copy a local GGUF model file into the model store.", run_engine_import)
    importer.add_argument("path", help="GGUF file in a folder Mucaro has been granted.")
    importer.add_argument("--name", default=None, help="Model reference, [namespace/]name[:tag]. Defaults to the file name.")
    importer.add_argument("--replace", action="store_true", help="Replace an existing model with the same reference.")
    importer.add_argument(
        "--capability",
        action="append",
        choices=MODEL_CAPABILITIES,
        help="Override the capabilities read from the file. Repeat for more than one.",
    )

    add("list", "List the models in the store.", run_engine_list)
    add("show", "Show one model and its manifest.", run_engine_show).add_argument("model", help="Model reference.")
    copier = add("cp", "Give a model a second name without copying its weights.", run_engine_cp)
    copier.add_argument("source", help="Existing model reference.")
    copier.add_argument("destination", help="New model reference.")
    add("rm", "Remove a model, and its weights if no other model uses them.", run_engine_rm).add_argument(
        "model", help="Model reference."
    )
