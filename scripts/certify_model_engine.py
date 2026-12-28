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
import http.client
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

from backend.app import model_api, model_api_keys, model_engine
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


def _model_api_call(port: int, method: str, path: str, body: dict[str, Any] | None = None, key: str | None = None) -> tuple[int, bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=120)
    headers = {"Content-Type": "application/json"} if body is not None else {}
    if key is not None:
        headers["Authorization"] = f"Bearer {key}"
    try:
        connection.request(method, path, body=json.dumps(body).encode("utf-8") if body is not None else None, headers=headers)
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def _model_api_observations(cfg: Settings) -> dict[str, Any]:
    """Call the model API listener the way another application would, against the engine that is already loaded."""
    created = model_api_keys.create_key("engine-live-cert", cfg=cfg, actor="engine-live-cert")
    key = created["key"]
    listener = model_api.start_listener(cfg, port=0)
    try:
        port = listener.port
        messages = [{"role": "user", "content": PROMPT}]
        health, _ = _model_api_call(port, "GET", "/health")
        without_key, _ = _model_api_call(port, "GET", "/v1/models")
        wrong_key, _ = _model_api_call(port, "GET", "/v1/models", key="mk-000000000000-" + "A" * 43)
        _, listing = _model_api_call(port, "GET", "/v1/models", key=key)
        chat_status, chat = _model_api_call(port, "POST", "/v1/chat/completions", {"model": MODEL_REF, "messages": messages, "max_tokens": 48}, key)
        stream_status, stream = _model_api_call(
            port, "POST", "/v1/chat/completions", {"model": MODEL_REF, "messages": messages, "max_tokens": 48, "stream": True}, key
        )
        completion_status, completion = _model_api_call(port, "POST", "/v1/completions", {"model": MODEL_REF, "prompt": "Once upon a time", "max_tokens": 32}, key)
        # The same model through the Ollama-format endpoints.
        limit = {"num_predict": 48}
        _, tags = _model_api_call(port, "GET", "/api/tags", key=key)
        _, running = _model_api_call(port, "GET", "/api/ps", key=key)
        o_chat_status, o_chat = _model_api_call(port, "POST", "/api/chat", {"model": MODEL_REF, "messages": messages, "stream": False, "options": limit}, key)
        o_stream_status, o_stream = _model_api_call(port, "POST", "/api/chat", {"model": MODEL_REF, "messages": messages, "options": limit}, key)
        o_generate_status, o_generate = _model_api_call(
            port, "POST", "/api/generate", {"model": MODEL_REF, "prompt": PROMPT, "stream": False, "options": limit}, key
        )
        engine_pids = [row["pid"] for row in SCHEDULER.ps(cfg)["loaded"]]
        model_api_keys.revoke_key(created["record"]["id"], cfg, actor="engine-live-cert")
        after_revoke, _ = _model_api_call(port, "GET", "/v1/models", key=key)
    finally:
        listener.stop()
    events = [line[6:] for line in stream.decode("utf-8", "replace").splitlines() if line.startswith("data: ")]
    pieces = 0
    for event in events:
        if event == "[DONE]":
            continue
        for choice in json.loads(event).get("choices", []):
            pieces += 1 if (choice.get("delta") or {}).get("content") else 0
    chat_reply = json.loads(chat) if chat_status == 200 else {}
    completion_reply = json.loads(completion) if completion_status == 200 else {}
    o_chat_reply = json.loads(o_chat) if o_chat_status == 200 else {}
    o_generate_reply = json.loads(o_generate) if o_generate_status == 200 else {}
    o_lines = [json.loads(line) for line in o_stream.decode("utf-8", "replace").splitlines() if line.strip()] if o_stream_status == 200 else []
    return {
        "health": health,
        "without_key": without_key,
        "wrong_key": wrong_key,
        "models": [card["id"] for card in json.loads(listing).get("data", [])],
        "chat_status": chat_status,
        "chat_text": (chat_reply.get("choices") or [{}])[0].get("message", {}).get("content") or "",
        "stream_status": stream_status,
        "stream_pieces": pieces,
        "stream_done": bool(events) and events[-1] == "[DONE]",
        "completion_status": completion_status,
        "completion_text": (completion_reply.get("choices") or [{}])[0].get("text") or "",
        "after_revoke": after_revoke,
        "ollama_tags": [row.get("name") for row in json.loads(tags).get("models", [])],
        "ollama_ps": [row.get("name") for row in json.loads(running).get("models", [])],
        "ollama_chat_status": o_chat_status,
        "ollama_chat_text": (o_chat_reply.get("message") or {}).get("content") or "",
        "ollama_chat_done": o_chat_reply.get("done") is True and int(o_chat_reply.get("eval_count") or 0) > 0,
        "ollama_stream_status": o_stream_status,
        "ollama_stream_pieces": sum(1 for line in o_lines if (line.get("message") or {}).get("content")),
        "ollama_stream_closings": [index for index, line in enumerate(o_lines) if line.get("done") is True],
        "ollama_stream_lines": len(o_lines),
        "ollama_stream_errors": sum(1 for line in o_lines if "error" in line),
        "ollama_generate_status": o_generate_status,
        "ollama_generate_text": o_generate_reply.get("response") or "",
        "engine_pids": engine_pids,
    }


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

    api = _model_api_observations(cfg)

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
        "model_api_refuses_without_its_key": api["without_key"] == 401 and api["wrong_key"] == 401 and api["health"] == 200,
        "model_api_lists_the_model": api["models"] == [f"{MODEL_REF}:latest"],
        "model_api_plain_chat_answered": api["chat_status"] == 200 and bool(api["chat_text"].strip()),
        "model_api_streamed_chat_in_pieces": api["stream_status"] == 200 and api["stream_pieces"] > 1 and api["stream_done"] is True,
        "model_api_completion_answered": api["completion_status"] == 200 and bool(api["completion_text"].strip()),
        "model_api_revoked_key_refused": api["after_revoke"] == 401,
        "model_api_reused_the_loaded_engine": api["engine_pids"] == [second_pid],
        "model_api_ollama_lists_the_model_and_shows_it_loaded": api["ollama_tags"] == [f"{MODEL_REF}:latest"] and api["ollama_ps"] == [f"{MODEL_REF}:latest"],
        "model_api_ollama_chat_answered": api["ollama_chat_status"] == 200 and bool(api["ollama_chat_text"].strip()) and api["ollama_chat_done"],
        "model_api_ollama_streamed_chat_in_lines": api["ollama_stream_status"] == 200
        and api["ollama_stream_pieces"] > 1
        and api["ollama_stream_closings"] == [api["ollama_stream_lines"] - 1]
        and api["ollama_stream_errors"] == 0,
        "model_api_ollama_generate_answered": api["ollama_generate_status"] == 200 and bool(api["ollama_generate_text"].strip()),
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
            "model_api": {key: api[key] for key in ("health", "without_key", "wrong_key", "chat_status", "stream_status", "stream_pieces", "completion_status", "after_revoke")}
            | {key: value for key, value in api.items() if key.startswith("ollama_") and not key.endswith("_text")},
        },
        "invariants": invariants,
        "limitations": [
            "The test model has 260 thousand parameters; answer quality and citation behaviour are not assessed.",
            "Answers are requested without sources because the test model cannot follow citation instructions.",
            "CPU only, Linux x86-64 only. Metal on Apple Silicon, the packaged macOS app and Windows are not exercised.",
            "The model API is exercised for chat (plain and streamed) and text completion in the OpenAI format, and for chat (plain and streamed), generate, the model list and the loaded-model list in the Ollama format; tool calls, structured output, embeddings, copy and delete through it are covered by the scripted-engine tests.",
            "Tool calls, embeddings, vision input, memory-fit refusal with a large model and keep-alive expiry are not exercised here; the scripted-engine tests cover their control flow.",
            "The packaged macOS app is checked separately (scripts/verify_macos_app.py); the model API has not been run there.",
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
