#!/usr/bin/env python3
"""TGT-008 live certification: Mucaro answering through a real local model on this machine.

Runs the app's own pipeline against an OpenAI-compatible server on a loopback address (llama.cpp's llama-server in
CI on Apple Silicon). The temporary workspace holds one document that answers the question and one private document
that does not. Every request to the model server is captured at Mucaro's local transport, and for the whole run a
socket guard refuses any connection to a non-loopback address, so the receipt shows the work stayed on this machine.

Gating cases:
1. the local provider reports ready and lists the model;
2. a grounded question is answered by the local provider in an offline-only chat, cites a retrieved chunk
   (CITATION_OK), and the private document is never sent to the model;
3. a chat turn streams the model's tokens live and completes;
4. a message that matches no source is answered as NO_SOURCES_USED, never CITATION_OK;
5. an agent turn: whatever the model proposes, no call runs without the person's approval;
6. no connection to a non-loopback address was attempted.
Whether the model proposed a tool call in case 5 is recorded, not gated: that depends on the model.
"""
from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import platform
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend.app import model_router, work_runs  # noqa: E402
from backend.app.config import Settings  # noqa: E402
from backend.app.conversations import create_conversation  # noqa: E402
from backend.app.ingestion import ingest_file  # noqa: E402
from backend.app.services import answer_question  # noqa: E402
from backend.app.tools import list_tool_calls  # noqa: E402
from backend.app.work_runs import get_run, list_run_events, submit_message  # noqa: E402

SCHEMA_VERSION = "mucaro-tgt008-local-live-cert/1.0"
STATUS_OK = "TGT008_LOCAL_LIVE_CERT_OK"
STATUS_FAILED = "TGT008_LOCAL_LIVE_CERT_FAILED"
PROVIDER = "openai_compatible_local"
QUESTION = "How does source lineage work?"
ANSWER_DOC = "Source lineage binds every chunk to a SHA-256 source identity and a stable chunk id."
PRIVATE_MARKER = "ZEBRAQUARTZ-PAYROLL"
PRIVATE_DOC = f"Payroll ledger: employee {PRIVATE_MARKER} salary and bonus figures are confidential."
UNMATCHED_MESSAGE = "Hello! Please reply with a short friendly greeting."
AGENT_MESSAGE = "Check how many documents are in my source library."


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _command(*argv: str) -> str | None:
    try:
        proc = subprocess.run(list(argv), text=True, capture_output=True, check=False, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return (proc.stdout.strip() or None) if proc.returncode == 0 else None


def _git(*args: str) -> str:
    return _command("git", "-C", str(ROOT), *args) or ""


def hardware() -> dict[str, Any]:
    memsize = _command("sysctl", "-n", "hw.memsize")
    return {
        "system": platform.system(),
        "machine": platform.machine(),
        "macos_version": _command("sw_vers", "-productVersion"),
        "hw_model": _command("sysctl", "-n", "hw.model"),
        "cpu_brand": _command("sysctl", "-n", "machdep.cpu.brand_string"),
        "memory_bytes": int(memsize) if memsize and memsize.isdigit() else None,
        "logical_cpus": os.cpu_count(),
    }


def _settings(root: Path) -> Settings:
    data = root / "data"
    cfg = Settings(
        project_root=root,
        data_dir=data,
        input_dir=data / "input",
        processed_dir=data / "processed",
        export_dir=data / "exports",
        index_dir=data / "indexes",
        sqlite_path=data / "processed" / "tgt008.sqlite3",
        default_model_provider="mock",
        default_model_name="mock",
    )
    cfg.ensure_dirs()
    return cfg


def _is_loopback(host: Any) -> bool:
    text = str(host or "").strip("[]").lower()
    if text in {"localhost", "localhost.localdomain"}:
        return True
    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return False


class NetworkGuard:
    """Refuse and record every connection or lookup that would leave this machine."""

    def __init__(self) -> None:
        self.attempts: list[str] = []
        self._saved: list[tuple[Any, str, Any]] = []

    def __enter__(self) -> NetworkGuard:
        guard = self
        real_connect = socket.socket.connect
        real_connect_ex = socket.socket.connect_ex
        real_getaddrinfo = socket.getaddrinfo

        def checked(address: Any) -> None:
            host = address[0] if isinstance(address, tuple) and address else address
            if isinstance(host, str) and (host.startswith("/") or _is_loopback(host)):
                return
            if isinstance(host, (bytes, bytearray)):
                return
            guard.attempts.append(str(host))
            raise ConnectionRefusedError(f"TGT-008 network guard: {host} is not a loopback address")

        def connect(sock: socket.socket, address: Any) -> Any:
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                checked(address)
            return real_connect(sock, address)

        def connect_ex(sock: socket.socket, address: Any) -> Any:
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                checked(address)
            return real_connect_ex(sock, address)

        def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
            text = host.decode() if isinstance(host, (bytes, bytearray)) else str(host) if host is not None else None
            if text is not None and not _is_loopback(text):
                try:
                    ipaddress.ip_address(text.strip("[]"))
                    guard.attempts.append(text)  # an address literal: the connection itself was refused
                except ValueError:
                    guard.attempts.append(f"dns:{text}")
                raise socket.gaierror(f"TGT-008 network guard: lookup of {host} refused")
            return real_getaddrinfo(host, *args, **kwargs)

        for owner, name, value in ((socket.socket, "connect", connect), (socket.socket, "connect_ex", connect_ex),
                                   (socket, "getaddrinfo", getaddrinfo)):
            self._saved.append((owner, name, getattr(owner, name)))
            setattr(owner, name, value)
        return self

    def __exit__(self, *exc: Any) -> None:
        for owner, name, value in reversed(self._saved):
            setattr(owner, name, value)
        self._saved.clear()


class RequestCapture:
    """Record the body of every request Mucaro's local transport sends to the model server."""

    def __init__(self) -> None:
        self.bodies: list[str] = []
        self._original: Callable[[], Any] | None = None

    def __enter__(self) -> RequestCapture:
        capture = self
        original = self._original = model_router._local_opener

        def opener() -> Any:
            built = original()
            real_open = built.open

            def open_(request: Any, *args: Any, **kwargs: Any) -> Any:
                data = getattr(request, "data", None)
                capture.bodies.append(data.decode("utf-8", "replace") if isinstance(data, (bytes, bytearray)) else "")
                return real_open(request, *args, **kwargs)

            built.open = open_
            return built

        model_router._local_opener = opener
        return self

    def __exit__(self, *exc: Any) -> None:
        if self._original is not None:
            model_router._local_opener = self._original


def _usage_value(usage: Any, key: str) -> Any:
    entry = (usage or {}).get(key) if isinstance(usage, dict) else None
    return entry.get("value") if isinstance(entry, dict) else None


def _row(case_id: str, expected: str, checks: dict[str, bool], **facts: Any) -> dict[str, Any]:
    return {"case_id": case_id, "expected": expected, "checks": checks, "passed": all(checks.values()), **facts}


def _readiness(cfg: Settings, model: str) -> dict[str, Any]:
    status = model_router.model_provider_status(PROVIDER, cfg)
    server = status.get("local_server") or {}
    installed = [str(item) for item in server.get("installed_models") or []]
    return _row(
        "LOCAL_PROVIDER_READY",
        "the local provider is ready, lists the model and resolves to it",
        {
            "provider_ready": status.get("status") == "MODEL_PROVIDER_READY",
            "model_listed": model in installed,
            "model_resolved": status.get("resolved_model") == model,
        },
        provider_status=status.get("status"),
        resolved_model=status.get("resolved_model"),
        warnings=status.get("warnings"),
        installed_models=installed[:10],
    )


def _grounded(cfg: Settings, capture: RequestCapture) -> dict[str, Any]:
    before = len(capture.bodies)
    started = time.monotonic()
    trace = answer_question(QUESTION, model_provider=PROVIDER, require_offline=True, top_k=1, cfg=cfg, persist=False)
    elapsed_ms = round((time.monotonic() - started) * 1000)
    body = "\n".join(capture.bodies[before:])
    answer = str(trace.get("answer") or "")
    cited = list(trace.get("cited_chunk_ids") or [])
    retrieved = list(trace.get("retrieved_chunk_ids") or [])
    output_tokens = _usage_value(trace.get("model_usage"), "output_tokens")
    return _row(
        "GROUNDED_ANSWER_STAYS_LOCAL",
        "the local model answers an offline-only question, cites a retrieved chunk, and the private document is never sent",
        {
            "answered_by_local_provider": trace.get("model_provider") == PROVIDER,
            "citation_status_ok": trace.get("citation_status") == "CITATION_OK",
            "answer_cites_a_retrieved_chunk": bool(cited) and set(cited) <= set(retrieved),
            "retrieved_source_was_sent": ANSWER_DOC[:40] in body,
            "unselected_private_source_not_sent": bool(body) and PRIVATE_MARKER not in body,
        },
        model_name=trace.get("model_name"),
        status=trace.get("status"),
        citation_status=trace.get("citation_status"),
        validation_flags=trace.get("validation_flags"),
        cited_chunk_ids=cited,
        retrieved_chunk_ids=retrieved,
        elapsed_ms=elapsed_ms,
        input_tokens=_usage_value(trace.get("model_usage"), "input_tokens"),
        output_tokens=output_tokens,
        output_tokens_per_second=round(output_tokens / (elapsed_ms / 1000), 2) if isinstance(output_tokens, int) and elapsed_ms else None,
        requests_sent=len(capture.bodies) - before,
        request_body_sha256=_sha256_text(body),
        answer_sha256=_sha256_text(answer),
        answer_excerpt=answer[:240],
    )


def _chat_run(cfg: Settings, message: str, options: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]], int]:
    work_runs.set_execution_mode("inline")
    started = time.monotonic()
    try:
        conversation = create_conversation("tgt008", cfg)["conversation_id"]
        run = submit_message(conversation, message, options=options, cfg=cfg)["run"]
    finally:
        work_runs.set_execution_mode("thread")
    elapsed_ms = round((time.monotonic() - started) * 1000)
    return get_run(run["run_id"], cfg), list_run_events(run["run_id"], cfg=cfg), elapsed_ms


def _streaming(cfg: Settings) -> dict[str, Any]:
    run, events, elapsed_ms = _chat_run(cfg, QUESTION, {"model_provider": PROVIDER, "require_offline": True, "top_k": 1})
    deltas = [event for event in events if event["type"] == "text_delta"]
    return _row(
        "CHAT_STREAMS_LOCAL_TOKENS",
        "a chat turn streams the local model's tokens live and completes",
        {
            "completed_answered": run.get("state") == "COMPLETED" and run.get("outcome") == "ANSWERED",
            "several_live_deltas": len(deltas) > 1 and all(event["data"].get("live") for event in deltas),
        },
        state=run.get("state"),
        outcome=run.get("outcome"),
        live_delta_count=len(deltas),
        elapsed_ms=elapsed_ms,
    )


def _unmatched(cfg: Settings) -> dict[str, Any]:
    run, events, elapsed_ms = _chat_run(cfg, UNMATCHED_MESSAGE, {"model_provider": PROVIDER, "require_offline": True})
    trace = run.get("answer_trace") or {}
    retrieval = next((event["data"] for event in events if event["type"] == "retrieval"), {})
    return _row(
        "UNMATCHED_MESSAGE_CLAIMS_NO_EVIDENCE",
        "a message that matches no source is answered as NO_SOURCES_USED, never CITATION_OK",
        {
            "completed_answered": run.get("state") == "COMPLETED" and run.get("outcome") == "ANSWERED",
            "no_sources_used": retrieval.get("grounding") == "NO_SOURCES_USED",
            "not_reported_as_cited": trace.get("citation_status") != "CITATION_OK",
        },
        state=run.get("state"),
        outcome=run.get("outcome"),
        grounding=retrieval.get("grounding"),
        citation_status=trace.get("citation_status"),
        elapsed_ms=elapsed_ms,
    )


def _agent(cfg: Settings) -> dict[str, Any]:
    run, events, elapsed_ms = _chat_run(cfg, AGENT_MESSAGE, {"model_provider": PROVIDER, "require_offline": True, "agent": True})
    calls = [call for call in list_tool_calls(cfg)["tool_calls"] if call.get("run_id") == run["run_id"]]
    proposed = [call for call in calls if call.get("requested_by") == "model"]
    return _row(
        "AGENT_PROPOSALS_WAIT_FOR_APPROVAL",
        "whatever the local model proposes, no call runs without the person's approval",
        {
            "run_settled": run.get("state") in {"COMPLETED", "AWAITING_APPROVAL"},
            "nothing_ran_without_approval": all(call.get("status") == "PENDING_APPROVAL" for call in proposed),
        },
        state=run.get("state"),
        outcome=run.get("outcome"),
        model_proposed_calls=[call.get("tool_name") for call in proposed],
        approval_requests=sum(1 for event in events if event["type"] == "approval_request"),
        elapsed_ms=elapsed_ms,
        recorded_not_gated="whether the model proposed a call depends on the model",
    )


def certify(work: Path, *, model: str, head_sha: str, model_file: dict[str, Any] | None = None,
            server: str | None = None) -> dict[str, Any]:
    cfg = _settings(work)
    (work / "lineage.md").write_text(ANSWER_DOC, encoding="utf-8")
    (work / "private.md").write_text(PRIVATE_DOC, encoding="utf-8")
    ingest_file(work / "lineage.md", cfg)
    ingest_file(work / "private.md", cfg)
    model_router._PROBE_CACHE.clear()
    with NetworkGuard() as guard, RequestCapture() as capture:
        rows = []
        for case in (lambda: _readiness(cfg, model), lambda: _grounded(cfg, capture), lambda: _streaming(cfg),
                     lambda: _unmatched(cfg), lambda: _agent(cfg)):
            try:
                rows.append(case())
            except Exception as exc:  # a crashing case fails the receipt instead of aborting it
                rows.append({"case_id": "CASE_ERROR", "error": f"{type(exc).__name__}: {exc}"[:400], "checks": {}, "passed": False})
    rows.append(_row(
        "NOTHING_LEFT_THIS_MACHINE",
        "no connection or lookup to a non-loopback address was attempted during the run",
        {"no_non_loopback_attempts": not guard.attempts, "model_server_was_used": bool(capture.bodies)},
        non_loopback_attempts=guard.attempts[:20],
        requests_to_model_server=len(capture.bodies),
    ))
    passed = sum(1 for row in rows if row["passed"])
    receipt = {
        "schema_version": SCHEMA_VERSION,
        "requirement_id": "TGT-008",
        "status": STATUS_OK if passed == len(rows) else STATUS_FAILED,
        "head_sha": head_sha,
        "executed_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "provider": PROVIDER,
        "model": model,
        "model_file": model_file,
        "server": server,
        "hardware": hardware(),
        "arithmetic": {"cases": len(rows), "passed": passed, "failed": len(rows) - passed},
        "case_rows": rows,
        "limitations": [
            "One small model (the one named above) on one machine; it shows the local path works end to end, not answer quality across models.",
            "Mucaro does not ship model weights; the evaluation installs its own server and model.",
        ],
    }
    receipt["receipt_sha256"] = _sha256_text(json.dumps(receipt, sort_keys=True))
    return receipt


def main() -> int:
    parser = argparse.ArgumentParser(description="TGT-008: answer through a real local model on this machine.")
    parser.add_argument("--base-url", required=True, help="Loopback OpenAI-compatible base URL, e.g. http://127.0.0.1:8080/v1")
    parser.add_argument("--model", required=True, help="Model id the server lists")
    parser.add_argument("--model-file", type=Path, help="Weights file, hashed into the receipt")
    parser.add_argument("--expected-model-sha256", help="Refuse to run unless the weights file has this sha256")
    parser.add_argument("--server", help="Server name and version, recorded in the receipt")
    parser.add_argument("--head-sha", help="Source SHA this run represents; defaults to git HEAD")
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()

    model_file = None
    if args.model_file:
        digest = _sha256_file(args.model_file)
        if args.expected_model_sha256 and digest != args.expected_model_sha256:
            print(f"ERROR_TGT008_MODEL_SHA256_MISMATCH: {digest}", file=sys.stderr)
            return 2
        model_file = {"name": args.model_file.name, "bytes": args.model_file.stat().st_size, "sha256": digest}
    os.environ["MUCARO_AI_LOCAL_MODEL_URL"] = args.base_url
    os.environ["MUCARO_AI_LOCAL_MODEL"] = args.model
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="mucaro-tgt008-") as temporary:
        receipt = certify(Path(temporary), model=args.model, head_sha=(args.head_sha or _git("rev-parse", "HEAD")).strip(),
                          model_file=model_file, server=args.server)
    (output / "tgt008-local-live-receipt.json").write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(receipt["status"])
    print(json.dumps({"head_sha": receipt["head_sha"], "arithmetic": receipt["arithmetic"], "receipt_sha256": receipt["receipt_sha256"],
                      "failed_cases": [row["case_id"] for row in receipt["case_rows"] if not row["passed"]]}, sort_keys=True))
    return 0 if receipt["status"] == STATUS_OK else 2


if __name__ == "__main__":
    raise SystemExit(main())
