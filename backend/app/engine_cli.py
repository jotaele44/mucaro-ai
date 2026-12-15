"""`mucaro engine` commands for the local model store (SD-015) and the built-in engine (SD-014).

Kept out of cli.py, which only wires these in. `mucaro models` already means model providers, so the store lives
under `engine`.

Each `mucaro` command is its own process with its own scheduler. `engine run` therefore loads the model, answers
and unloads it when the command ends; `engine ps` and `engine stop` work from the registry file, which also
lists engines started by a running Mucaro app or server.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .config import Settings
from .engine_source import materialize_engine
from .model_download import ModelPullError, discard_partials, pull_model
from .model_engine import engine_status, list_registered, reap_registered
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


def run_engine_ps(args: argparse.Namespace, cfg: Settings) -> int:
    payload = {"status": "ENGINE_PS_OK", "engine": engine_status(cfg), "instances": list_registered(cfg)}
    if args.format == "json":
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return 0
    print(payload["status"])
    print(f"engine\t{payload['engine']['status']}\t{payload['engine']['binary'] or '-'}")
    for row in payload["instances"]:
        state = "running" if row["alive"] else "gone"
        owner = "this process" if row["owned_by_this_process"] else ("running Mucaro" if row["supervisor_alive"] else "no owner")
        print(f"{row['ref']}\tpid {row['pid']}\t{state}\t{_size(int(row.get('size_bytes') or 0))}\t{owner}")
    return 0


def run_engine_stop(args: argparse.Namespace, cfg: Settings) -> int:
    payload = reap_registered(cfg, include_live_supervisors=True)
    if payload["status"] == "ENGINE_REAP_OK":
        payload["status"] = "ENGINE_STOPPED"
    if args.format == "json":
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    else:
        print(payload["status"])
        for instance_id in payload["stopped"]:
            print(f"stopped {instance_id}")
        for instance_id in payload["cleared"]:
            print(f"cleared {instance_id}")
    return 0 if payload["status"] == "ENGINE_STOPPED" else 2


def run_engine_run(args: argparse.Namespace, cfg: Settings) -> int:
    # Imported here: the router pulls in the whole answer path, which the store commands do not need.
    from .model_router import ENGINE_PROVIDER, generate_answer

    streamed = args.format == "text"

    def show(delta: str) -> None:
        print(delta, end="", flush=True)

    result = generate_answer(
        args.prompt, [], model_provider=ENGINE_PROVIDER, model_name=args.model, cfg=cfg, ungrounded=True,
        on_text_delta=show if streamed else None,
    )
    if streamed:
        print()
    else:
        print(json.dumps({"status": "ENGINE_RUN_OK", **result}, indent=2, ensure_ascii=False))
    return 0


def run_engine_pull(args: argparse.Namespace, cfg: Settings) -> int:
    """Download one model in the foreground. Ctrl-C stops it and keeps what arrived, so the next run continues."""
    text = args.format == "text"
    if args.discard_partials:
        discarded = discard_partials(cfg)
        if not args.source:
            _emit(discarded, args.format)
            return 0
        if text:
            print(f"discarded {discarded['removed']} partial download(s), {_size(discarded['bytes_freed'])}")
    if not args.source:
        raise ModelPullError("ERROR_MODEL_PULL_SOURCE_INVALID", "name what to pull, for example hf.co/<org>/<repo>:Q4_K_M")

    def show(kind: str, data: dict[str, Any]) -> None:
        if not text:
            return
        if kind == "resolved":
            print(f"{data['repo']}@{data['revision'][:12]}  {data['filename']}  {_size(data['size'])}  ->  {data['ref']}")
        elif kind == "resumed":
            print(f"continuing from {_size(data['received_bytes'])}")
        elif kind == "progress":
            percent = 100 * data["received_bytes"] // data["total_bytes"]
            print(f"\r{percent:3d}%  {_size(data['received_bytes'])} of {_size(data['total_bytes'])}", end="", flush=True)
        elif kind == "verifying":
            print("\nchecking sha256")
        elif kind in {"retrying", "restarted"}:
            print(f"\n{kind}: {json.dumps(data)}")

    try:
        payload = pull_model(args.source, cfg, name=args.name, replace=args.replace, progress=show)
    except KeyboardInterrupt:
        print("\nstopped; the partial download is kept, run the same command to continue", file=sys.stderr)
        return 130
    _emit(payload, args.format)
    return 0


def _add_pull_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("source", nargs="?", default=None, help="hf.co/<org>/<repo>[:<file.gguf or quantization label>][@<revision>]")
    parser.add_argument("--name", default=None, help="Model reference to store it under. Defaults to the file name.")
    parser.add_argument("--replace", action="store_true", help="Replace an existing model with the same reference.")
    parser.add_argument("--discard-partials", action="store_true", help="Delete unfinished downloads first (or only, when no source is given).")


def register_pull_alias(subcommands: Any) -> None:
    """`mucaro pull` is the short form of `mucaro engine pull`, with a progress line by default."""
    parser = subcommands.add_parser("pull", help="Download a GGUF model from Hugging Face into the model store.")
    parser.add_argument("--format", choices=["json", "text"], default="text", help="Output format.")
    _add_pull_arguments(parser)
    parser.set_defaults(handler=run_engine_pull)


def run_engine_fetch_binary(args: argparse.Namespace, cfg: Settings) -> int:
    payload = materialize_engine(
        manifest_path=Path(args.manifest) if args.manifest else None,
        target=args.target,
        destination=Path(args.dest) if args.dest else None,
        archive=Path(args.archive) if args.archive else None,
        cfg=cfg,
    )
    if args.format == "text":
        print(f"installed {payload['release']} for {payload['target']}: {payload['member_count']} files, {_size(payload['total_bytes'])}")
        print(payload["directory"])
    else:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    return 0


def register_engine_commands(subcommands: Any) -> None:
    engine = subcommands.add_parser("engine", help="Manage the local model store and the built-in engine.")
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
    add("ps", "List running engine processes for this data directory.", run_engine_ps)
    add("stop", "Stop every running engine process for this data directory.", run_engine_stop)
    runner = add("run", "Answer one prompt with a model from the store, without sources.", run_engine_run)
    runner.add_argument("model", help="Model reference.")
    runner.add_argument("prompt", help="The prompt.")
    _add_pull_arguments(add("pull", "Download a GGUF model from Hugging Face, verify it and add it to the store.", run_engine_pull))
    fetcher = add(
        "fetch-binary",
        "Download the pinned engine build for a source checkout, verify it and install it. Packaged apps carry their own.",
        run_engine_fetch_binary,
    )
    fetcher.add_argument("--target", default=None, help="Pinned target, for example linux-x64 or macos-arm64. Defaults to this computer.")
    fetcher.add_argument("--dest", default=None, help="Directory to install into. Defaults to Mucaro's runtime/bin.")
    fetcher.add_argument("--manifest", default=None, help="Pinned engine manifest. Defaults to packaging/engine/llama-cpp.json.")
    fetcher.add_argument("--archive", default=None, help="Use an already downloaded release archive instead of downloading.")
