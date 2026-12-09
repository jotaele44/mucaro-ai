"""Live certification of the built-in model engine (SD-014) with the real, pinned ``llama-server``.

Downloads the engine build and the tiny test model pinned in ``packaging/engine/llama-cpp.json``, verifies both
against their pinned digests, and then drives them only through Mucaro's own code: the GGUF reader, the model
store, the scheduler and the ``builtin_engine`` provider. It writes a JSON receipt and exits 0 only when every
invariant holds.

The test model has 260 thousand parameters. It proves that a real engine loads a real model file and answers
through Mucaro; it says nothing about answer quality, and it cannot follow citation instructions, so the answers
here are requested without sources.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import socket
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from backend.app import model_engine
from backend.app.config import Settings
from backend.app.engine_source import (
    fetch_test_model,
    host_target,
    load_engine_manifest,
    materialize_engine,
    verify_pinned_file,
)
from backend.app.gguf_meta import summarize_gguf
from backend.app.model_engine import EngineError, list_registered
from backend.app.model_router import ENGINE_PROVIDER, ModelProviderError, generate_answer, model_provider_status
from backend.app.model_scheduler import SCHEDULER, lease
from backend.app.model_store import ModelStoreError, import_model
from backend.app.permissions import grant_directory

STATUS_OK = "MODEL_ENGINE_LIVE_CERT_OK"
STATUS_FAILED = "MODEL_ENGINE_LIVE_CERT_FAILED"
SCHEMA_VERSION = "mucaro-model-engine-live-cert/1.0"
MODEL_REF = "cert-stories260k"
PROMPT = "Once upon a time"
FAILURES = (EngineError, ModelStoreError, ModelProviderError, OSError, ValueError, KeyError, IndexError, RuntimeError)


def _settings(root: Path) -> Settings:
    cfg = Settings(
        project_root=root,
        data_dir=root / "data",
        input_dir=root / "data" / "input",
        processed_dir=root / "data" / "processed",
        export_dir=root / "data" / "exports",
        index_dir=root / "data" / "indexes",
        sqlite_path=root / "data" / "processed" / "engine-live.sqlite3",
        default_model_provider="mock",
        default_model_name="mock",
    )
    cfg.ensure_dirs()
    return cfg


def _status_of(url: str, key: str | None = None) -> int:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}"} if key else {})
    try:
        with opener.open(request, timeout=10) as response:
            return int(response.status)
    except urllib.error.HTTPError as exc:
        return int(exc.code)


def _other_address() -> str | None:
    """An address of this computer that is not loopback, or ``None`` when it has none."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 9))  # documentation address; a UDP connect sends nothing
            address = probe.getsockname()[0]
    except OSError:
        return None
    return None if address.startswith("127.") else address


def _accepts(address: str, port: int) -> bool:
    try:
        with socket.create_connection((address, port), timeout=2):
            return True
    except OSError:
        return False


def _wait_gone(pid: int, seconds: float = 10.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not model_engine._pid_alive(pid):
            return True
        time.sleep(0.05)
    return False


def certify(work: Path, *, engine_archive: Path | None, model_file: Path | None) -> dict[str, Any]:
    manifest = load_engine_manifest()
    target = host_target()
    cfg = _settings(work / "project")
    tools = work / "runtime-bin"
    downloads = work / "downloads"
    downloads.mkdir()

    installed = materialize_engine(target=target, destination=tools, archive=engine_archive, cfg=cfg)
    if model_file is None:
        model_path = fetch_test_model(downloads, cfg=cfg)
    else:
        model_path = downloads / manifest["test_model"]["name"]
        model_path.write_bytes(model_file.read_bytes())
        verify_pinned_file(model_path, manifest["test_model"])

    os.environ["MUCARO_AI_BUNDLED_TOOLS_DIR"] = str(tools)
    os.environ["MUCARO_AI_BUNDLED_TOOLS_ONLY"] = "1"
    for name in ("MUCARO_AI_ENGINE_MODEL", "MUCARO_AI_ENGINE_KEEP_ALIVE", "MUCARO_AI_ENGINE_MAX_LOADED", "MUCARO_AI_ENGINE_CONTEXT"):
        os.environ.pop(name, None)
    SCHEDULER.reopen()

    header = summarize_gguf(model_path)
    grant_directory(downloads, cfg, granted_by="engine-live-cert")
    imported = import_model(str(model_path), MODEL_REF, cfg)["model"]
    provider = model_provider_status(ENGINE_PROVIDER, cfg)

    plain = generate_answer(PROMPT, [], model_provider=ENGINE_PROVIDER, model_name=MODEL_REF, cfg=cfg, ungrounded=True)
    pieces: list[str] = []
    streamed = generate_answer(
        PROMPT, [], model_provider=ENGINE_PROVIDER, model_name=MODEL_REF, cfg=cfg, ungrounded=True, on_text_delta=pieces.append
    )

    loaded = SCHEDULER.ps(cfg)["loaded"]
    registered = list_registered(cfg)
    with lease(MODEL_REF, cfg) as instance:
        first_pid = instance.pid
        port = instance.port
        key_file = Path(instance.key_file)
        command_line = model_engine._command_line(first_pid)
        without_key = _status_of(f"{instance.base_url}/models")
        wrong_key = _status_of(f"{instance.base_url}/models", "not-the-key")
        with_key = _status_of(f"{instance.base_url}/models", instance.api_key)
        health = _status_of(f"http://127.0.0.1:{port}/health")
        key_file_mode = oct(key_file.stat().st_mode & 0o777)
        other = _other_address()
        reachable_elsewhere = _accepts(other, port) if other else None

    os.kill(first_pid, signal.SIGKILL)
    killed_gone = _wait_gone(first_pid)
    recovered = generate_answer(PROMPT, [], model_provider=ENGINE_PROVIDER, model_name=MODEL_REF, cfg=cfg, ungrounded=True)
    after_restart = SCHEDULER.ps(cfg)["loaded"]
    second_pid = after_restart[0]["pid"] if after_restart else None

    unloaded = SCHEDULER.unload(MODEL_REF, cfg)
    second_gone = _wait_gone(second_pid) if second_pid else False
    port_free = not _accepts("127.0.0.1", port)
    left_registered = list_registered(cfg)

    invariants = {
        "engine_install_matches_pin": installed["status"] == "ENGINE_INSTALLED" and installed["source_sha256"] == manifest["targets"][target]["sha256"],
        "real_gguf_header_read": header.get("architecture") == "llama" and header.get("kind") == "text",
        "model_imported_under_its_digest": imported["digest"] == f"sha256:{manifest['test_model']['sha256']}" and imported["complete"] is True,
        "provider_ready_with_bundled_engine": provider["status"] == "MODEL_PROVIDER_READY" and provider["local_server"]["engine"]["bundled"] is True,
        "plain_answer_from_engine": plain["model_provider"] == ENGINE_PROVIDER and bool(plain["answer"].strip()) and plain["streamed"] is False,
        "usage_reported_by_engine": plain["model_usage"]["output_tokens"]["classification"] == "PROVIDER_REPORTED" and plain["model_usage"]["output_tokens"]["value"] > 0,
        "streamed_answer_in_pieces": streamed["streamed"] is True and len(pieces) > 1 and "".join(pieces).strip() == streamed["answer"],
        "one_engine_loaded_and_registered": len(loaded) == 1 and loaded[0]["alive"] is True and len(registered) == 1 and registered[0]["pid"] == loaded[0]["pid"],
        "listener_is_loopback": "--host 127.0.0.1" in " ".join(command_line.split()) and reachable_elsewhere is not True,
        "health_is_public": health == 200,
        "request_without_key_refused": without_key == 401 and wrong_key == 401,
        "request_with_key_accepted": with_key == 200,
        "key_file_private": key_file_mode == "0o600",
        "killed_engine_restarted_and_answered": killed_gone and bool(recovered["answer"].strip()) and second_pid not in (None, first_pid),
        "unload_stops_engine_and_frees_port": unloaded["status"] == "ENGINE_MODEL_UNLOADED" and second_gone and port_free,
        "unload_removes_key_file_and_registry_row": not key_file.exists() and left_registered == [],
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "status": STATUS_OK if all(invariants.values()) else STATUS_FAILED,
        "scope": "REAL_ENGINE_TINY_MODEL_CPU_RUNTIME_ONLY",
        "engine": {
            "project": manifest["project"],
            "release": manifest["release"],
            "license": manifest["license"]["spdx"],
            "target": target,
            "archive_sha256": manifest["targets"][target]["sha256"],
            "installed_files": installed["member_count"],
            "installed_bytes": installed["total_bytes"],
        },
        "fixtures": {"test_model_sha256": manifest["test_model"]["sha256"], "test_model_bytes": manifest["test_model"]["bytes"]},
        "observations": {
            "gguf": {key: header.get(key) for key in ("architecture", "kind", "context_length")},
            "context_tokens": loaded[0]["context_tokens"] if loaded else None,
            "plain_output_tokens": plain["model_usage"]["output_tokens"]["value"],
            "stream_pieces": len(pieces),
            "http": {"health": health, "without_key": without_key, "wrong_key": wrong_key, "with_key": with_key},
            "non_loopback_address_checked": other is not None,
            "reachable_on_non_loopback_address": reachable_elsewhere,
            "engine_restarted": second_pid not in (None, first_pid),
        },
        "invariants": invariants,
        "limitations": [
            "The test model has 260 thousand parameters; answer quality and citation behaviour are not assessed.",
            "Answers are requested without sources because the test model cannot follow citation instructions.",
            "CPU only, Linux x86-64 only. Metal on Apple Silicon, the packaged macOS app and Windows are not exercised.",
            "Tool calls, embeddings, vision input, memory-fit refusal with a large model and keep-alive expiry are not exercised here; the scripted-engine tests cover their control flow.",
            "SD-014 stays open until the bundled engine is verified inside the packaged macOS app.",
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="Where to write the JSON receipt.")
    parser.add_argument("--head-sha", default=None, help="Commit the receipt is for.")
    parser.add_argument("--engine-archive", type=Path, default=None, help="Use an already downloaded engine archive.")
    parser.add_argument("--model-file", type=Path, default=None, help="Use an already downloaded test model.")
    args = parser.parse_args(argv)

    if host_target() != "linux-x64":
        result: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "status": STATUS_FAILED,
            "detail": "this certification runs on Linux x86-64 only",
        }
    else:
        with tempfile.TemporaryDirectory(prefix="mucaro-engine-cert-") as work:
            try:
                result = certify(Path(work), engine_archive=args.engine_archive, model_file=args.model_file)
            except FAILURES as exc:  # the receipt records the failure instead of a traceback
                result = {
                    "schema_version": SCHEMA_VERSION,
                    "status": STATUS_FAILED,
                    "detail": f"{type(exc).__name__}: {getattr(exc, 'status', '')} {exc}".strip(),
                }
            finally:
                with contextlib.suppress(OSError, RuntimeError):
                    SCHEDULER.shutdown()
    result["head_sha"] = args.head_sha
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    print(result["status"])
    print(json.dumps(result, sort_keys=True, ensure_ascii=False))
    return 0 if result["status"] == STATUS_OK else 2


if __name__ == "__main__":
    raise SystemExit(main())
