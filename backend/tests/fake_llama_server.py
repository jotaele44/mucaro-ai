"""Scripted stand-in for ``llama-server``, run as a separate process by the engine tests.

It accepts the arguments Mucaro passes, records them, and serves the small part of the API Mucaro uses:
``GET /health``, ``GET /v1/models``, ``POST /v1/chat/completions`` (plain, streamed, and with tools),
``POST /v1/completions`` and ``POST /v1/embeddings``. It loads no model and generates nothing; replies are fixed. Behaviour is chosen with environment variables:

``FAKE_ENGINE_RECORD``   directory; each start writes ``start-<pid>.json`` with its arguments and LLAMA_* variables
``FAKE_ENGINE_MODE``     ``ok`` (default), ``exit_on_start``, ``never_ready``, ``crash_on_chat``,
                         ``crash_on_chat_once`` (the first process to get a chat request dies, later ones answer),
                         ``crash_mid_stream`` (a streamed answer stops after its first piece and the process dies),
                         ``slow_stream`` (a streamed answer sends one piece, then waits until the caller goes away)
                         ``stream_tools`` (a streamed request with tools gets its tool call in pieces)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MODE = os.environ.get("FAKE_ENGINE_MODE", "ok")
RECORD = Path(os.environ["FAKE_ENGINE_RECORD"]) if os.environ.get("FAKE_ENGINE_RECORD") else None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True)
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--api-key-file", required=True)
    parser.add_argument("--alias", required=True)
    parser.add_argument("--ctx-size", type=int, default=0)
    parser.add_argument("--embeddings", action="store_true")
    parser.add_argument("--no-ui", action="store_true")
    args = parser.parse_args()

    keys = [line.strip() for line in Path(args.api_key_file).read_text(encoding="utf-8").splitlines() if line.strip() and not line.startswith("#")]
    if RECORD is not None:
        RECORD.mkdir(parents=True, exist_ok=True)
        (RECORD / f"start-{os.getpid()}.json").write_text(
            json.dumps({
                "argv": sys.argv[1:],
                "pid": os.getpid(),
                "key_file_mode": oct(os.stat(args.api_key_file).st_mode & 0o777),
                "llama_env": sorted(key for key in os.environ if key.upper().startswith("LLAMA_")),
                "model_exists": Path(args.model).is_file(),
            }),
            encoding="utf-8",
        )
    print(f"fake engine starting for {args.alias}", flush=True)
    if MODE == "exit_on_start":
        print("error: failed to load model", flush=True)
        return 1
    if MODE == "never_ready":
        time.sleep(600)
        return 0

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            return

        def _json(self, code: int, payload: dict) -> None:
            body = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self) -> bool:
            if self.headers.get("Authorization") in {f"Bearer {key}" for key in keys}:
                return True
            self._json(401, {"error": {"code": 401, "message": "Invalid API Key", "type": "authentication_error"}})
            return False

        def do_GET(self) -> None:
            if self.path in {"/health", "/v1/health"}:
                self._json(200, {"status": "ok"})
            elif self.path == "/v1/models":
                if self._authorized():
                    self._json(200, {"data": [{"id": args.alias}]})
            else:
                self._json(404, {"error": {"code": 404}})

        def do_POST(self) -> None:
            payload = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            if not self._authorized():
                return
            if MODE == "crash_on_chat":
                os._exit(3)
            if MODE == "crash_on_chat_once" and RECORD is not None:
                marker = RECORD / "crashed-once"
                if not marker.exists():
                    marker.write_text("1", encoding="utf-8")
                    os._exit(3)
            if RECORD is not None:
                with (RECORD / "requests.jsonl").open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps({"pid": os.getpid(), "path": self.path, "payload": payload}) + "\n")
            usage = {"prompt_tokens": 11, "completion_tokens": 5, "total_tokens": 16}
            if payload.get("tools") and payload.get("stream") and MODE == "stream_tools":
                name = payload["tools"][0]["function"]["name"]
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                pieces = [
                    {"index": 0, "id": "call_1", "type": "function", "function": {"name": name, "arguments": ""}},
                    {"index": 0, "function": {"arguments": '{"city": '}},
                    {"index": 0, "function": {"arguments": '"Ponce"}'}},
                ]
                for piece in pieces:
                    self.wfile.write(f"data: {json.dumps({'choices': [{'delta': {'tool_calls': [piece]}}]})}\n\n".encode())
                self.wfile.write(f"data: {json.dumps({'choices': [{'delta': {}, 'finish_reason': 'tool_calls'}]})}\n\n".encode())
                self.wfile.write(f"data: {json.dumps({'choices': [], 'usage': usage})}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")
                return
            if payload.get("tools"):
                name = payload["tools"][0]["function"]["name"]
                message = {"role": "assistant", "content": None, "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": name, "arguments": "{}"}}
                ]}
                self._json(200, {"choices": [{"message": message}], "usage": usage})
                return
            if self.path == "/v1/embeddings":
                inputs = payload.get("input")
                inputs = inputs if isinstance(inputs, list) else [inputs]
                data = [{"object": "embedding", "index": index, "embedding": [0.25, -0.5, float(index)]} for index in range(len(inputs))]
                self._json(200, {"object": "list", "model": args.alias, "data": data, "usage": {"prompt_tokens": 3, "total_tokens": 3}})
                return
            if self.path == "/v1/completions":
                text = f"Engine completion from {args.alias}."
                if payload.get("stream"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    for index in range(0, len(text), 9):
                        self.wfile.write(f"data: {json.dumps({'choices': [{'text': text[index:index + 9]}]})}\n\n".encode())
                    self.wfile.write(b"data: [DONE]\n\n")
                    return
                self._json(200, {"object": "text_completion", "model": args.alias, "choices": [{"text": text, "index": 0}], "usage": usage})
                return
            if payload.get("mucaro_test_error"):
                self._json(400, {"error": {"code": 400, "message": "the engine did not like this request", "type": "invalid_request_error"}})
                return
            user = payload["messages"][-1]["content"]
            user = user if isinstance(user, str) else json.dumps(user)
            chunk_id = user.split('chunk_id="', 1)[1].split('"', 1)[0] if 'chunk_id="' in user else "none"
            text = f"Engine answer from {args.alias} (chunk_id={chunk_id})."
            if payload.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                if MODE in {"crash_mid_stream", "slow_stream"}:
                    event = {"choices": [{"delta": {"content": text[:9]}}]}
                    self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
                    self.wfile.flush()
                    if MODE == "crash_mid_stream":
                        os._exit(3)
                    try:
                        while True:
                            time.sleep(0.05)
                            self.wfile.write(b": waiting\n\n")
                            self.wfile.flush()
                    except OSError:
                        if RECORD is not None:
                            (RECORD / "caller-gone").write_text("1", encoding="utf-8")
                    return
                for index in range(0, len(text), 9):
                    event = {"choices": [{"delta": {"content": text[index:index + 9]}}]}
                    self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
                self.wfile.write(f"data: {json.dumps({'choices': [], 'usage': usage})}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")
                return
            self._json(200, {"choices": [{"message": {"role": "assistant", "content": text}}], "usage": usage})

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"fake engine listening on {args.host}:{args.port}", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
