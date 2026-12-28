"""A minimal Model Context Protocol (MCP) client, standard library only.

Each operation opens one short session: `initialize`, the `notifications/initialized`
notification, then a single request (`tools/list` or `tools/call`), then the session is
closed. Nothing stays running between calls.

Two transports:
  stdio  the server is a local command; JSON-RPC messages are newline-delimited JSON on
         its stdin/stdout. It runs with a minimal environment, no shell, and is killed when
         the session ends or a deadline passes.
  http   the "Streamable HTTP" transport: JSON-RPC messages are POSTed to one URL and the
         reply is either application/json or a text/event-stream carrying the response.

Every session goes through the permission engine (`mcp.invoke`, plus `subprocess.execute`
for a local command). Replies are bounded in size and time, and nothing a server returns
is trusted: callers fence it before a model sees it.
"""

from __future__ import annotations

import contextlib
import json
import os
import queue
import subprocess
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from .config import Settings, settings
from .permission_engine import PermissionEngineError, PermissionRequest
from .permission_engine import require as require_permission

PROTOCOL_VERSION = "2025-06-18"
CLIENT_INFO = {"name": "mucaro-ai", "version": "1"}
DEFAULT_TIMEOUT_SECONDS = 60.0
MAX_MESSAGE_BYTES = 2_000_000
MAX_STDERR_LINES = 40


class McpError(RuntimeError):
    def __init__(self, status: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


@dataclass(frozen=True)
class ServerTarget:
    """How to reach one server. Built by mcp_servers from saved settings, never by a model."""

    server_id: str
    transport: str  # "stdio" | "http"
    command: tuple[str, ...] = ()
    url: str = ""
    api_key: str = ""
    local: bool = True
    extra_env: dict[str, str] = field(default_factory=dict)


def _minimal_environment(extra: dict[str, str]) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in ("PATH", "SYSTEMROOT", "WINDIR", "HOME", "TMPDIR", "TEMP", "TMP", "LANG"):
        value = os.environ.get(key)
        if value:
            env[key] = value
    env.update(extra)
    return env


def _gate(target: ServerTarget, purpose: str, cfg: Settings, *, approved: bool) -> None:
    # Reading the tool list is the operator's own action in Settings. Running a tool is proposed by the
    # model (or a schedule) and is allowed only with a person's approval of that exact call.
    origin = "operator" if purpose == "list_tools" else "agent"
    requests = [
        PermissionRequest(capability="mcp.invoke", subject=f"mcp_client.{purpose}", target=f"mcp:{target.server_id}",
                          origin=origin, approved=approved),
    ]
    if target.transport == "stdio":
        requests.append(PermissionRequest(capability="subprocess.execute", subject=f"mcp_client.{purpose}",
                                          target=target.command[0] if target.command else None,
                                          origin=origin, approved=approved))
    try:
        for request in requests:
            require_permission(request, cfg=cfg)
    except PermissionEngineError as exc:
        raise McpError(exc.status, exc.detail) from exc


def _request(message_id: int, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": message_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


INITIALIZE_PARAMS = {"protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": CLIENT_INFO}
INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}


def _result_of(message: dict[str, Any], method: str) -> dict[str, Any]:
    if "error" in message:
        error = message["error"] if isinstance(message["error"], dict) else {}
        detail = str(error.get("message") or "error")[:300]
        raise McpError("ERROR_MCP_SERVER_ERROR", f"The server refused {method}: {detail}")
    result = message.get("result")
    if not isinstance(result, dict):
        raise McpError("ERROR_MCP_PROTOCOL", f"The server's reply to {method} has no result object.")
    return result


# --- stdio ----------------------------------------------------------------------------------


class _StdioSession:
    def __init__(self, target: ServerTarget, deadline: float) -> None:
        if not target.command:
            raise McpError("ERROR_MCP_SERVER_INVALID", "This server has no command.")
        self.deadline = deadline
        self.stderr: list[str] = []
        self.lines: queue.Queue[bytes | None] = queue.Queue()
        try:
            self.process = subprocess.Popen(
                list(target.command),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=_minimal_environment(target.extra_env),
                shell=False,
            )
        except (OSError, ValueError) as exc:
            raise McpError("ERROR_MCP_START_FAILED", f"Could not start {target.command[0]}: {exc}") from exc
        threading.Thread(target=self._read_stdout, daemon=True).start()
        threading.Thread(target=self._read_stderr, daemon=True).start()

    def _read_stdout(self) -> None:
        stream = self.process.stdout
        with contextlib.suppress(OSError, ValueError):
            while stream is not None:
                line = stream.readline(MAX_MESSAGE_BYTES + 1)
                if not line:
                    break
                self.lines.put(line)
        self.lines.put(None)

    def _read_stderr(self) -> None:
        stream = self.process.stderr
        with contextlib.suppress(OSError, ValueError):
            for raw in stream or ():
                if len(self.stderr) < MAX_STDERR_LINES:
                    self.stderr.append(raw.decode("utf-8", errors="replace").rstrip()[:300])

    def send(self, message: dict[str, Any]) -> None:
        stdin = self.process.stdin
        try:
            if stdin is None:
                raise OSError("stdin closed")
            stdin.write(json.dumps(message, separators=(",", ":")).encode("utf-8") + b"\n")
            stdin.flush()
        except (OSError, ValueError) as exc:
            raise McpError("ERROR_MCP_CONNECTION_LOST", f"The server stopped accepting messages: {exc}") from exc

    def receive(self, message_id: int) -> dict[str, Any]:
        while True:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise McpError("ERROR_MCP_TIMEOUT", "The server did not answer in time.")
            try:
                line = self.lines.get(timeout=remaining)
            except queue.Empty as exc:
                raise McpError("ERROR_MCP_TIMEOUT", "The server did not answer in time.") from exc
            if line is None:
                hint = f" Last output: {self.stderr[-1]}" if self.stderr else ""
                raise McpError("ERROR_MCP_CONNECTION_LOST", f"The server exited before answering.{hint}")
            if len(line) > MAX_MESSAGE_BYTES:
                raise McpError("ERROR_MCP_REPLY_TOO_LARGE", f"A reply was larger than {MAX_MESSAGE_BYTES} bytes.")
            text = line.strip()
            if not text:
                continue
            try:
                message = json.loads(text)
            except ValueError as exc:
                raise McpError("ERROR_MCP_PROTOCOL", "The server wrote something that is not JSON-RPC on stdout.") from exc
            # Notifications and the server's own requests are ignored; this client offers no capabilities.
            if isinstance(message, dict) and message.get("id") == message_id and ("result" in message or "error" in message):
                return message

    def close(self) -> None:
        with contextlib.suppress(OSError, ValueError):
            if self.process.stdin:
                self.process.stdin.close()
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.process.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.process.wait(timeout=2)


def _stdio_exchange(target: ServerTarget, method: str, params: dict[str, Any] | None, timeout: float) -> dict[str, Any]:
    session = _StdioSession(target, time.monotonic() + timeout)
    try:
        session.send(_request(1, "initialize", INITIALIZE_PARAMS))
        _result_of(session.receive(1), "initialize")
        session.send(INITIALIZED)
        session.send(_request(2, method, params))
        return _result_of(session.receive(2), method)
    finally:
        session.close()


# --- Streamable HTTP ------------------------------------------------------------------------


def _parse_http_reply(body: bytes, content_type: str, message_id: int) -> dict[str, Any] | None:
    """A plain JSON reply (one response or a batch); SSE replies are read by `_read_sse_reply`."""
    if not body.strip():
        return None
    try:
        message = json.loads(body)
    except ValueError as exc:
        raise McpError("ERROR_MCP_PROTOCOL", "The server's reply is not JSON.") from exc
    if isinstance(message, list):  # a batch: pick our response
        message = next((item for item in message if isinstance(item, dict) and item.get("id") == message_id), None)
    return message if isinstance(message, dict) else None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the key to another address; an MCP endpoint answers where it was saved."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http_post(target: ServerTarget, message: dict[str, Any], session_id: str | None, deadline: float) -> tuple[dict[str, Any] | None, str | None]:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise McpError("ERROR_MCP_TIMEOUT", "The server did not answer in time.")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "MCP-Protocol-Version": PROTOCOL_VERSION,
    }
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    if target.api_key:
        headers["Authorization"] = f"Bearer {target.api_key}"
    request = urllib.request.Request(target.url, data=json.dumps(message).encode("utf-8"), headers=headers, method="POST")
    # Loopback traffic never goes through an environment proxy; a network server is reached like any other host.
    handlers: list[urllib.request.BaseHandler] = [_NoRedirect()]
    if target.local:
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(request, timeout=max(1.0, remaining)) as response:
            content_type = response.headers.get("Content-Type", "")
            new_session = response.headers.get("Mcp-Session-Id") or session_id
            if "id" not in message:
                return None, new_session  # a notification: nothing to wait for, even if the server opened a stream
            if "text/event-stream" in content_type:
                # The server may keep the stream open after answering, so read event by event and stop at our reply.
                reply = _read_sse_reply(response, int(message["id"]), deadline)
            else:
                body = response.read(MAX_MESSAGE_BYTES + 1)
                if len(body) > MAX_MESSAGE_BYTES:
                    raise McpError("ERROR_MCP_REPLY_TOO_LARGE", f"A reply was larger than {MAX_MESSAGE_BYTES} bytes.")
                reply = _parse_http_reply(body, content_type, int(message["id"]))
    except urllib.error.HTTPError as exc:
        status = "ERROR_MCP_UNAUTHORIZED" if exc.code in {401, 403} else "ERROR_MCP_HTTP"
        raise McpError(status, f"The server answered HTTP {exc.code}.") from exc
    except TimeoutError as exc:
        raise McpError("ERROR_MCP_TIMEOUT", "The server did not answer in time.") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise McpError("ERROR_MCP_UNREACHABLE", f"Could not reach the server: {getattr(exc, 'reason', exc)}") from exc
    if reply is None:
        raise McpError("ERROR_MCP_PROTOCOL", f"The server's reply to {message['method']} carried no response.")
    return reply, new_session


def _read_sse_reply(response: Any, message_id: int, deadline: float) -> dict[str, Any] | None:
    """The JSON-RPC response with `message_id` from an SSE stream, read only as far as it."""
    total = 0
    data: list[str] = []
    while True:
        if time.monotonic() > deadline:
            raise McpError("ERROR_MCP_TIMEOUT", "The server did not answer in time.")
        raw = response.readline(MAX_MESSAGE_BYTES + 1)
        total += len(raw)
        if total > MAX_MESSAGE_BYTES:
            raise McpError("ERROR_MCP_REPLY_TOO_LARGE", f"A reply was larger than {MAX_MESSAGE_BYTES} bytes.")
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if line.startswith("data:"):
            data.append(line[5:].lstrip())
            continue
        if line and raw:
            continue  # event:, id:, retry: and comments (keep-alives) carry nothing we need
        if data:  # a blank line, or the end of the stream, closes an event
            try:
                event = json.loads("\n".join(data))
            except ValueError:
                event = None
            data = []
            if isinstance(event, dict) and event.get("id") == message_id and ("result" in event or "error" in event):
                return event
        if not raw:
            return None


def _http_exchange(target: ServerTarget, method: str, params: dict[str, Any] | None, timeout: float) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    reply, session_id = _http_post(target, _request(1, "initialize", INITIALIZE_PARAMS), None, deadline)
    _result_of(reply or {}, "initialize")
    _http_post(target, INITIALIZED, session_id, deadline)
    reply, _ = _http_post(target, _request(2, method, params), session_id, deadline)
    return _result_of(reply or {}, method)


# --- public ---------------------------------------------------------------------------------


def _exchange(target: ServerTarget, method: str, params: dict[str, Any] | None, *, purpose: str, approved: bool,
              timeout: float, cfg: Settings) -> dict[str, Any]:
    _gate(target, purpose, cfg, approved=approved)
    if target.transport == "stdio":
        return _stdio_exchange(target, method, params, timeout)
    if target.transport == "http":
        return _http_exchange(target, method, params, timeout)
    raise McpError("ERROR_MCP_SERVER_INVALID", f"Unknown transport: {target.transport}.")


def list_tools(target: ServerTarget, *, timeout: float = DEFAULT_TIMEOUT_SECONDS, cfg: Settings = settings) -> list[dict[str, Any]]:
    """The server's raw tool list (first page). Callers sanitise it before keeping or showing it."""
    result = _exchange(target, "tools/list", {}, purpose="list_tools", approved=False, timeout=timeout, cfg=cfg)
    tools = result.get("tools")
    if not isinstance(tools, list):
        raise McpError("ERROR_MCP_PROTOCOL", "The server's tool list is not a list.")
    return [tool for tool in tools if isinstance(tool, dict)]


def call_tool(target: ServerTarget, tool: str, arguments: dict[str, Any], *, approved: bool,
              timeout: float = DEFAULT_TIMEOUT_SECONDS, cfg: Settings = settings) -> dict[str, Any]:
    """Run one tool. `approved` is true only when a person approved this exact call."""
    return _exchange(target, "tools/call", {"name": tool, "arguments": arguments}, purpose="call_tool",
                     approved=approved, timeout=timeout, cfg=cfg)
