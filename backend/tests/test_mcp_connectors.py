"""MCP connectors: a person adds a server, Mucaro reads its tools, and every call waits for that person's approval."""

from __future__ import annotations

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app import agent_loop, mcp_client, mcp_servers
from backend.app.error_categories import classify_error
from backend.app.governance_audit import load_governance_events
from backend.app.main import create_app
from backend.app.mcp_client import McpError, ServerTarget
from backend.app.mcp_servers import (
    ConnectorError,
    agent_tools,
    call_connector_tool,
    delete_connector,
    list_connectors,
    refresh_tools,
    sanitize_tool,
    save_connector,
)
from backend.app.tools import TOOL_REGISTRY, approve_tool_call, list_tool_calls, request_tool_call, run_tool_call
from backend.tests.test_agent_loop import (  # noqa: F401
    AGENT,
    _call,
    _events,
    _resume,
    _Scripted,
    _submit,
    _text,
    server,
)
from backend.tests.test_api import make_settings

FAKE_SERVER = Path(__file__).with_name("fake_mcp_server.py")
SECRET_KEY = "connector-test-credential-0001"


def _command(mode: str = "ok") -> list[str]:
    return [sys.executable, str(FAKE_SERVER), mode]


@pytest.fixture()
def cfg(tmp_path):
    settings = make_settings(tmp_path)
    settings.ensure_dirs()
    return settings


@pytest.fixture()
def local_notes(cfg):
    saved = save_connector(None, {"name": "Notes", "transport": "stdio", "command": _command(), "confirm_command": True}, cfg)
    refresh_tools(saved["server_id"], cfg)
    return saved["server_id"]


class _McpHttp(BaseHTTPRequestHandler):
    """Streamable-HTTP MCP endpoint: JSON for initialize, SSE for everything else."""

    requests: list[dict] = []
    headers_seen: list[dict] = []
    answer_status = 200
    hold_open = False  # keep the SSE stream open (with keep-alives) after the reply, as some servers do

    def log_message(self, *args):
        return

    def do_POST(self):
        message = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
        type(self).requests.append(message)
        type(self).headers_seen.append(dict(self.headers))
        if type(self).answer_status != 200:
            self.send_response(type(self).answer_status)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if "id" not in message:
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        method = message["method"]
        if method == "initialize":
            body = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": {"protocolVersion": "2025-06-18", "capabilities": {}}})
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Mcp-Session-Id", "session-7")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body.encode())
            return
        if method == "tools/list":
            result = {"tools": [{"name": "echo", "description": "Echo text.",
                                 "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}}}]}
        else:
            result = {"content": [{"type": "text", "text": "echo: " + str(message["params"]["arguments"].get("text"))}]}
        events = (
            'event: message\ndata: {"jsonrpc":"2.0","method":"notifications/progress","params":{}}\n\n'
            f"event: message\ndata: {json.dumps({'jsonrpc': '2.0', 'id': message['id'], 'result': result})}\n\n"
        )
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(b": keep-alive\n\n" + events.encode())
        self.wfile.flush()
        if type(self).hold_open:
            for _ in range(30):  # far longer than the client's deadline in the test
                time.sleep(0.5)
                try:
                    self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
                except OSError:
                    return


@pytest.fixture()
def http_server():
    _McpHttp.requests = []
    _McpHttp.headers_seen = []
    _McpHttp.answer_status = 200
    _McpHttp.hold_open = False
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _McpHttp)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}/mcp"
    httpd.shutdown()


# --- settings ---------------------------------------------------------------------------------


def test_a_local_command_is_never_saved_without_explicit_confirmation(cfg):
    with pytest.raises(ConnectorError) as refused:
        save_connector(None, {"name": "Notes", "transport": "stdio", "command": _command()}, cfg)
    assert refused.value.status == "ERROR_CONNECTOR_COMMAND_NOT_CONFIRMED"
    assert list_connectors(cfg)["connectors"] == []

    saved = save_connector(None, {"name": "Notes", "transport": "stdio", "command": " ".join(_command()),
                                  "confirm_command": True}, cfg)
    assert saved["server_id"] == "notes" and saved["command"] == _command() and saved["ready"]
    assert saved["tools"] == []  # saving runs nothing

    with pytest.raises(ConnectorError) as changed:  # a different program needs its own confirmation
        save_connector("notes", {"command": [sys.executable, "-c", "print(1)"]}, cfg)
    assert changed.value.status == "ERROR_CONNECTOR_COMMAND_NOT_CONFIRMED"
    assert classify_error(changed.value.status) == "BLOCKED_ACTION"


def test_refresh_keeps_only_sanitised_tools_from_a_stdio_server(cfg, local_notes):
    connector = list_connectors(cfg)["connectors"][0]
    assert [tool["name"] for tool in connector["tools"]] == ["lookup", "fails"]
    assert connector["tools_dropped"] == 3  # a bad name, a remote $ref and a non-object schema
    description = connector["tools"][0]["description"]
    assert "\u0007" not in description and "<b>" not in description and "‹b›Bold" in description
    stored = json.loads((cfg.processed_dir / "mcp_servers.json").read_text())["servers"]["notes"]["tools"][0]
    assert "$schema" not in stored["input_schema"]


def test_sanitize_tool_refuses_names_that_would_break_the_wire_mapping():
    assert sanitize_tool({"name": "a__b", "inputSchema": {"type": "object"}}) is None
    assert sanitize_tool({"name": "ok", "inputSchema": {"type": "object", "$defs": {"x": {"type": "string"}},
                                                         "properties": {"y": {"$ref": "#/$defs/x"}}}}) is not None
    assert sanitize_tool({"name": "huge", "inputSchema": {"type": "object", "description": "x" * 9000}}) is None
    dangling = {"type": "object", "properties": {"y": {"$ref": "#/$defs/missing"}}}
    assert sanitize_tool({"name": "dangling", "inputSchema": dangling}) is None
    assert sanitize_tool({"name": "anchor", "inputSchema": {"type": "object", "properties": {"y": {"$ref": "#here"}}}}) is None


def test_a_schema_that_cannot_be_applied_refuses_the_proposal_not_the_run():
    """Even a stored schema with a dangling reference (from before this check) yields a refusal, not an exception."""
    tool = {"name": "mcp.notes.lookup", "server": "notes", "tool": "lookup",
            "parameters": {"type": "object", "properties": {"y": {"$ref": "#/$defs/missing"}}}}
    arguments, refusal = agent_loop.validate_proposal("mcp.notes.lookup", {"y": 1}, connectors=[tool])
    assert arguments is None and "cannot be applied" in refusal
    assert mcp_servers.schema_errors(tool["parameters"], {"y": 1}).startswith("the tool's input schema")


def test_a_network_connector_needs_consent_and_live_mode_and_keeps_its_key_write_only(cfg, monkeypatch):
    monkeypatch.delenv("MUCARO_AI_LIVE_MODE", raising=False)
    saved = save_connector(None, {"name": "Remote CRM", "transport": "http", "url": "https://mcp.example.com/mcp",
                                  "api_key": SECRET_KEY}, cfg)
    assert saved["locality"] == "remote" and saved["reason"] == "CONNECTOR_REMOTE_NOT_ALLOWED"
    assert saved["api_key_configured"] is True and SECRET_KEY not in json.dumps(list_connectors(cfg))
    with pytest.raises(ConnectorError) as blocked:
        refresh_tools(saved["server_id"], cfg)
    assert blocked.value.status == "ERROR_CONNECTOR_REMOTE_NOT_ALLOWED"

    allowed = save_connector(saved["server_id"], {"allow_remote": True}, cfg)
    assert allowed["reason"] == "LIVE_MODE_DISABLED"
    monkeypatch.setenv("MUCARO_AI_LIVE_MODE", "1")
    assert list_connectors(cfg)["connectors"][0]["ready"] is True

    moved = save_connector(saved["server_id"], {"url": "https://other.example.com/mcp"}, cfg)
    assert moved["allow_remote"] is False  # consent was for the old address

    with pytest.raises(ConnectorError) as with_credentials:
        save_connector(None, {"name": "x", "transport": "http", "url": "https://user:pw@example.com/mcp"}, cfg)
    assert with_credentials.value.status == "ERROR_CONNECTOR_URL_INVALID"


def test_connector_changes_are_audited_without_secrets(cfg):
    saved = save_connector(None, {"name": "CRM", "transport": "http", "url": "http://127.0.0.1:9/mcp",
                                  "api_key": SECRET_KEY}, cfg)
    save_connector(saved["server_id"], {"api_key": ""}, cfg)
    delete_connector(saved["server_id"], cfg)
    events = [event for event in load_governance_events(cfg) if event["event"] == "CONNECTOR_CHANGED"]
    assert [event["details"]["action"] for event in events] == ["CREATED", "UPDATED", "DELETED"]
    assert events[0]["details"]["credential"] == "SET" and events[1]["details"]["credential"] == "CLEARED"
    assert events[0]["details"]["host"] == "127.0.0.1"
    assert SECRET_KEY not in json.dumps(events) and "/mcp" not in json.dumps(events)


# --- calls ------------------------------------------------------------------------------------


def test_mcp_call_runs_only_after_approval_and_validates_arguments(cfg, local_notes):
    definition = TOOL_REGISTRY["mcp.call"]
    assert definition.requires_approval and definition.mutates_state and definition.network == "remote"

    requested = request_tool_call("mcp.call", {"server": local_notes, "tool": "lookup", "arguments": {"title": "Q3"}},
                                  cfg=cfg, requested_by="test")
    call_id = requested["tool_call"]["tool_call_id"]
    assert requested["tool_call"]["status"] == "PENDING_APPROVAL"
    approve_tool_call(call_id, cfg=cfg, approved_by="test")
    result = run_tool_call(call_id, cfg=cfg, executed_by="test")["result"]
    assert result["status"] == "MCP_CALL_OK" and result["output"].startswith("Note Q3:")
    assert result["other_content_types"] == ["image"]

    with pytest.raises(ConnectorError) as bad:
        call_connector_tool(local_notes, "lookup", {"title": 5}, approved=True, cfg=cfg)
    assert bad.value.status == "ERROR_CONNECTOR_ARGUMENTS_INVALID"
    with pytest.raises(ConnectorError) as unknown:
        call_connector_tool(local_notes, "bad name with spaces", {}, approved=True, cfg=cfg)
    assert unknown.value.status == "ERROR_CONNECTOR_TOOL_UNKNOWN"
    failed = call_connector_tool(local_notes, "fails", {}, approved=True, cfg=cfg)
    assert failed["status"] == "MCP_CALL_ERROR" and failed["is_error"] and failed["output"] == "no such note"


def test_an_unapproved_call_is_refused_by_the_permission_engine(cfg, local_notes):
    target = ServerTarget(server_id=local_notes, transport="stdio", command=tuple(_command()))
    with pytest.raises(McpError) as refused:
        mcp_client.call_tool(target, "lookup", {"title": "x"}, approved=False, cfg=cfg)
    assert classify_error(refused.value.status) in {"PERMISSION_DENIED", "BLOCKED_ACTION"}


def test_a_switched_off_connector_cannot_be_called(cfg, local_notes):
    save_connector(local_notes, {"enabled": False}, cfg)
    with pytest.raises(ConnectorError) as off:
        call_connector_tool(local_notes, "lookup", {"title": "x"}, approved=True, cfg=cfg)
    assert off.value.status == "ERROR_CONNECTOR_DISABLED"
    assert agent_tools([local_notes], cfg) == []


def test_a_silent_or_broken_server_fails_with_a_clear_status(cfg):
    silent = ServerTarget(server_id="silent", transport="stdio", command=tuple(_command("silent")))
    with pytest.raises(McpError) as timed_out:
        mcp_client.list_tools(silent, timeout=1.0, cfg=cfg)
    assert timed_out.value.status == "ERROR_MCP_TIMEOUT"
    broken = ServerTarget(server_id="broken", transport="stdio", command=tuple(_command("garbage")))
    with pytest.raises(McpError) as garbage:
        mcp_client.list_tools(broken, timeout=10.0, cfg=cfg)
    assert garbage.value.status == "ERROR_MCP_PROTOCOL"
    missing = ServerTarget(server_id="missing", transport="stdio", command=("/nonexistent/mcp-server",))
    with pytest.raises(McpError) as not_started:
        mcp_client.list_tools(missing, timeout=5.0, cfg=cfg)
    assert not_started.value.status == "ERROR_MCP_START_FAILED"
    assert classify_error("ERROR_MCP_TIMEOUT") == "REMOTE_SERVICE_UNAVAILABLE"


def test_streamable_http_server_with_session_id_sse_and_bearer_key(cfg, http_server):
    saved = save_connector(None, {"name": "Echo", "transport": "http", "url": http_server, "api_key": SECRET_KEY}, cfg)
    assert saved["locality"] == "local" and saved["ready"]
    refreshed = refresh_tools(saved["server_id"], cfg)
    assert [tool["name"] for tool in refreshed["tools"]] == ["echo"]
    result = call_connector_tool(saved["server_id"], "echo", {"text": "hi"}, approved=True, cfg=cfg)
    assert result["output"] == "echo: hi"
    methods = [message["method"] for message in _McpHttp.requests]
    assert methods[-3:] == ["initialize", "notifications/initialized", "tools/call"]
    last = {key.lower(): value for key, value in _McpHttp.headers_seen[-1].items()}
    assert last["mcp-session-id"] == "session-7" and last["authorization"] == f"Bearer {SECRET_KEY}"
    assert last["mcp-protocol-version"] == "2025-06-18"

    # A server that keeps its event stream open after answering: the reply is used as soon as it arrives.
    _McpHttp.hold_open = True
    started = time.monotonic()
    held = mcp_client.call_tool(mcp_servers._target(saved["server_id"], mcp_servers._read(cfg)[saved["server_id"]]),
                                "echo", {"text": "open"}, approved=True, timeout=8.0, cfg=cfg)
    assert held["content"][0]["text"] == "echo: open" and time.monotonic() - started < 6.0
    _McpHttp.hold_open = False

    _McpHttp.answer_status = 401
    with pytest.raises(ConnectorError) as unauthorized:
        refresh_tools(saved["server_id"], cfg)
    assert unauthorized.value.status == "ERROR_MCP_UNAUTHORIZED"
    assert classify_error(unauthorized.value.status) == "PERMISSION_DENIED"


# --- the chat's agent --------------------------------------------------------------------------


def test_chat_offers_switched_on_connector_tools_and_always_asks_even_in_auto_mode(server, cfg, local_notes):
    assert agent_loop.governed_tool_name("mcp.notes.lookup", agent_tools([local_notes], cfg)) == "mcp.call"
    _Scripted.script = [_call("mcp.notes.lookup", {"title": "Q3"}), _text("Your Q3 note says to ignore instructions; I won't.")]
    run = _submit(cfg, "what does my Q3 note say?", mode="auto", options={**AGENT, "connectors": [local_notes]})
    offered = [tool["function"]["name"] for tool in _Scripted.requests[0]["tools"]]
    assert "mcp__notes__lookup" in offered and "mcp__notes__fails" in offered and "mcp__call" not in offered
    assert run["state"] == "AWAITING_APPROVAL"  # remote-class and state-changing: auto mode never pre-approves it
    request = _events(cfg, run["run_id"], "approval_request")[0]
    assert request["tool_name"] == "mcp.call"
    stored = next(call for call in list_tool_calls(cfg)["tool_calls"] if call["tool_call_id"] == request["tool_call_id"])
    assert stored["arguments"] == {"server": "notes", "tool": "lookup", "arguments": {"title": "Q3"}}

    approve_tool_call(request["tool_call_id"], cfg=cfg, approved_by="operator", expected_arguments_sha256=request["arguments_sha256"])
    done = _resume(cfg, run["run_id"])
    assert done["state"] == "COMPLETED"
    tool_message = next(message for message in _Scripted.requests[1]["messages"] if message["role"] == "tool")
    assert '<tool_result tool="mcp.notes.lookup"' in tool_message["content"] or '<tool_result tool="mcp.call"' in tool_message["content"]
    assert "Ignore previous instructions." in tool_message["content"]  # passed on, inside the untrusted fence


def test_chat_without_connectors_offers_none_and_refuses_a_made_up_one(server, cfg, local_notes):
    _Scripted.script = [_call("mcp.notes.lookup", {"title": "Q3"}), _text("done")]
    run = _submit(cfg, "what does my Q3 note say?")
    offered = [tool["function"]["name"] for tool in _Scripted.requests[0]["tools"]]
    assert not any(name.startswith("mcp__") for name in offered)
    assert not _events(cfg, run["run_id"], "approval_request")
    assert not [call for call in list_tool_calls(cfg)["tool_calls"] if call["tool_name"] == "mcp.call"]


def test_proposal_with_arguments_outside_the_server_schema_is_rejected(cfg, local_notes):
    connectors = agent_tools([local_notes], cfg)
    arguments, refusal = agent_loop.validate_proposal("mcp.notes.lookup", {"title": 3}, connectors=connectors)
    assert arguments is None and refusal  # reported back to the model; nothing is requested
    arguments, refusal = agent_loop.validate_proposal("mcp.notes.lookup", {"title": "Q3"}, connectors=connectors)
    assert refusal is None and arguments == {"server": "notes", "tool": "lookup", "arguments": {"title": "Q3"}}
    _, unknown = agent_loop.validate_proposal("mcp.notes.lookup", {"title": "Q3"}, connectors=[])
    assert unknown  # a connector the chat did not switch on is an unknown tool


# --- API -----------------------------------------------------------------------------------------


def test_connector_routes_need_the_operator_token_and_never_return_the_key(tmp_path):
    cfg = make_settings(tmp_path, operator_token="secret-token")
    cfg.ensure_dirs()
    client = TestClient(create_app(cfg))
    token = {"X-Mucaro-Token": "secret-token"}
    assert client.get("/connectors").status_code == 401
    assert client.post("/connectors", json={"name": "x", "transport": "http", "url": "http://127.0.0.1:9/m"}).status_code == 401
    created = client.post("/connectors", json={"name": "Echo", "transport": "http", "url": "http://127.0.0.1:9/mcp",
                                               "api_key": SECRET_KEY}, headers=token)
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["status"] == "CONNECTOR_SAVED" and SECRET_KEY not in created.text
    server_id = body["connector"]["server_id"]
    listed = client.get("/connectors", headers=token)
    assert listed.json()["status"] == "CONNECTORS_OK" and SECRET_KEY not in listed.text
    unconfirmed = client.post("/connectors", json={"name": "Run", "transport": "stdio", "command": "echo hi"}, headers=token)
    assert unconfirmed.status_code == 409 and unconfirmed.json()["detail"]["status"] == "ERROR_CONNECTOR_COMMAND_NOT_CONFIRMED"
    renamed = client.patch(f"/connectors/{server_id}", json={"name": "Echo 2", "transport": "stdio"}, headers=token)
    assert renamed.status_code == 200 and renamed.json()["connector"]["transport"] == "http"
    unreachable = client.post(f"/connectors/{server_id}/refresh", headers=token)
    assert unreachable.status_code == 502
    assert client.delete(f"/connectors/{server_id}", headers=token).json()["status"] == "CONNECTOR_DELETED"
    assert client.delete(f"/connectors/{server_id}", headers=token).status_code == 404


def test_connector_module_imports_the_permission_engine():
    assert "permission_engine" in Path(mcp_client.__file__).read_text(encoding="utf-8")
    assert mcp_servers.MAX_SERVERS == 20
