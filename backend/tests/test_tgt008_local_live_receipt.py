"""TGT-008 receipt logic against a protocol-faithful fake server; the real run is the macOS workflow."""
from __future__ import annotations

import importlib.util
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from backend.app import model_router
from backend.tests.test_local_model import MODEL, _FakeOpenAI

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("certify_tgt008_local_live", ROOT / "scripts" / "certify_tgt008_local_live.py")
script = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(script)


class _UncitedServer(BaseHTTPRequestHandler):
    """Answers every question without citing anything."""

    def log_message(self, *args):
        return

    def do_GET(self):
        body = json.dumps({"data": [{"id": MODEL}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
        text = "Lineage is handled somehow."
        if payload.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for piece in (text[:10], text[10:]):
                self.wfile.write(f"data: {json.dumps({'choices': [{'delta': {'content': piece}}]})}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")
            return
        body = json.dumps({"choices": [{"message": {"role": "assistant", "content": text}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _serve(handler, monkeypatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("MUCARO_AI_LOCAL_MODEL_URL", f"http://127.0.0.1:{server.server_address[1]}/v1")
    monkeypatch.setenv("MUCARO_AI_LOCAL_MODEL", MODEL)
    model_router._PROBE_CACHE.clear()
    return server


@pytest.fixture()
def faithful(monkeypatch):
    _FakeOpenAI.requests = []
    server = _serve(_FakeOpenAI, monkeypatch)
    yield server
    server.shutdown()
    model_router._PROBE_CACHE.clear()


def _failed(receipt: dict) -> dict[str, list[str]]:
    return {row["case_id"]: [name for name, ok in row["checks"].items() if not ok] for row in receipt["case_rows"] if not row["passed"]}


def test_tgt008_receipt_passes_when_the_local_model_answers_with_citations(faithful, tmp_path: Path) -> None:
    receipt = script.certify(tmp_path / "work", model=MODEL, head_sha="a" * 40)
    assert receipt["status"] == script.STATUS_OK, _failed(receipt)
    assert receipt["arithmetic"] == {"cases": 6, "passed": 6, "failed": 0}
    grounded = next(row for row in receipt["case_rows"] if row["case_id"] == "GROUNDED_ANSWER_STAYS_LOCAL")
    assert grounded["citation_status"] == "CITATION_OK" and grounded["requests_sent"] >= 1


def test_tgt008_receipt_fails_when_the_answer_is_uncited(monkeypatch, tmp_path: Path) -> None:
    server = _serve(_UncitedServer, monkeypatch)
    try:
        receipt = script.certify(tmp_path / "work", model=MODEL, head_sha="a" * 40)
    finally:
        server.shutdown()
    assert receipt["status"] == script.STATUS_FAILED
    assert "citation_status_ok" in _failed(receipt)["GROUNDED_ANSWER_STAYS_LOCAL"]


def test_tgt008_receipt_fails_when_private_content_reaches_the_model(faithful, monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(script, "ANSWER_DOC", script.ANSWER_DOC + " " + script.PRIVATE_MARKER)
    receipt = script.certify(tmp_path / "work", model=MODEL, head_sha="a" * 40)
    assert "unselected_private_source_not_sent" in _failed(receipt)["GROUNDED_ANSWER_STAYS_LOCAL"]


def test_tgt008_receipt_fails_when_anything_reaches_for_the_network(faithful, monkeypatch, tmp_path: Path) -> None:
    real_readiness = script._readiness

    def leaky(cfg, model):
        with pytest.raises(OSError):
            socket.create_connection(("192.0.2.10", 443), timeout=1)
        return real_readiness(cfg, model)

    monkeypatch.setattr(script, "_readiness", leaky)
    receipt = script.certify(tmp_path / "work", model=MODEL, head_sha="a" * 40)
    assert _failed(receipt)["NOTHING_LEFT_THIS_MACHINE"] == ["no_non_loopback_attempts"]
    row = next(row for row in receipt["case_rows"] if row["case_id"] == "NOTHING_LEFT_THIS_MACHINE")
    assert row["non_loopback_attempts"] == ["192.0.2.10"]


def test_network_guard_allows_loopback_and_restores_the_socket_module() -> None:
    original = socket.socket.connect
    with script.NetworkGuard() as guard:
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        with socket.create_connection(listener.getsockname(), timeout=2):
            pass
        listener.close()
        with pytest.raises(OSError):
            socket.getaddrinfo("example.com", 443)
    assert guard.attempts == ["dns:example.com"]
    assert socket.socket.connect is original
