"""Model API for other applications (SD-016): its listener, its keys and the OpenAI-compatible endpoints.

The listener is the real one (uvicorn on a loopback socket) and requests are real HTTP. The engine behind it is
`fake_llama_server.py`, so these tests establish how requests are admitted, forwarded and relayed, not what a model
answers. The last section is the negative gate: the model API has an explicit list of routes and loads none of the
modules that hold sources, memory, tools, conversations or the database.
"""
from __future__ import annotations

import http.client
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.app import cli as cli_module
from backend.app import model_api, model_api_keys
from backend.app.cli import main as cli_main
from backend.app.config import Settings
from backend.app.governance_audit import load_governance_events
from backend.app.main import create_app
from backend.app.model_scheduler import SCHEDULER
from backend.app.model_store import import_model
from backend.tests.test_model_engine import (  # noqa: F401 (fixtures)
    cfg,
    option,
    record,
    requests_seen,
    starts,
)
from backend.tests.test_model_store import text_model

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the fake engine is a POSIX shell wrapper")

CHAT = {"model": "tiny", "messages": [{"role": "user", "content": "Say something."}]}


@pytest.fixture()
def listener(cfg: Settings) -> Iterator[model_api.ModelApiListener]:  # noqa: F811
    started = model_api.start_listener(cfg, port=0)
    yield started
    started.stop()


@pytest.fixture()
def key(cfg: Settings) -> str:  # noqa: F811
    return model_api_keys.create_key("test app", cfg=cfg, actor="test")["key"]


def call(
    listener: model_api.ModelApiListener,
    method: str,
    path: str,
    body: Any = None,
    *,
    key: str | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", listener.port, timeout=30)
    sent = dict(headers or {})
    if key is not None:
        sent["Authorization"] = f"Bearer {key}"
    data = None
    if body is not None:
        data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        sent.setdefault("Content-Type", "application/json")
    try:
        connection.request(method, path, body=data, headers=sent)
        response = connection.getresponse()
        return response.status, {name.lower(): value for name, value in response.getheaders()}, response.read()
    finally:
        connection.close()


def events(raw: bytes) -> list[str]:
    return [line[len("data: "):] for line in raw.decode("utf-8").splitlines() if line.startswith("data: ")]


def wait_until(check: Any, seconds: float = 10.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.05)
    return False


# --- who may call ---------------------------------------------------------------------------------------------


def test_health_is_open_and_everything_else_needs_a_key(listener: model_api.ModelApiListener, key: str) -> None:
    status, _, body = call(listener, "GET", "/health")
    assert (status, json.loads(body)) == (200, {"status": "MODEL_API_OK"})

    for path, method in (("/v1/models", "GET"), ("/v1/chat/completions", "POST"), ("/v1/no-such-route", "GET"), ("/", "GET")):
        status, headers, body = call(listener, method, path, CHAT if method == "POST" else None)
        assert status == 401, path
        assert headers["www-authenticate"] == "Bearer"
        error = json.loads(body)["error"]
        assert (error["type"], error["code"], error["mucaro_status"]) == ("authentication_error", "invalid_api_key", "ERROR_MODEL_API_KEY_INVALID")

    for wrong in ("not-a-key", key[:-1] + ("A" if key[-1] != "A" else "B"), "mk-000000000000-" + key.rsplit("-", 1)[1][:43]):
        assert call(listener, "GET", "/v1/models", key=wrong)[0] == 401, wrong
    assert call(listener, "GET", "/v1/models", headers={"Authorization": f"Basic {key}"})[0] == 401
    assert call(listener, "GET", "/v1/models", headers={"X-Mucaro-Token": key})[0] == 401
    assert call(listener, "GET", "/v1/models", key=key)[0] == 200


def test_the_operator_token_does_not_open_the_model_api_and_a_model_api_key_does_not_open_mucaro(cfg: Settings) -> None:  # noqa: F811
    token = "operator-token-for-this-test-0123456789"
    guarded = replace(cfg, operator_token=token)
    key = model_api_keys.create_key("test app", cfg=guarded, actor="test")["key"]
    started = model_api.start_listener(guarded, port=0)
    try:
        assert call(started, "GET", "/v1/models", key=token)[0] == 401
        assert call(started, "GET", "/v1/models", headers={"X-Mucaro-Token": token})[0] == 401
        assert call(started, "GET", "/v1/models", key=key)[0] == 200
    finally:
        started.stop()

    mucaro = TestClient(create_app(guarded))
    assert mucaro.get("/engine/models", headers={"X-Mucaro-Token": token}).status_code == 200
    assert mucaro.get("/engine/models", headers={"X-Mucaro-Token": key}).status_code == 401
    assert mucaro.get("/engine/models", headers={"Authorization": f"Bearer {key}"}).status_code == 401


def test_a_revoked_key_stops_working_at_the_next_request(listener: model_api.ModelApiListener, cfg: Settings, key: str) -> None:  # noqa: F811
    assert call(listener, "GET", "/v1/models", key=key)[0] == 200
    key_id = key.split("-")[1]
    assert model_api_keys.revoke_key(key_id, cfg, actor="test")["status"] == "MODEL_API_KEY_REVOKED"
    assert call(listener, "GET", "/v1/models", key=key)[0] == 401
    assert model_api_keys.revoke_key(key_id, cfg, actor="test")["status"] == "MODEL_API_KEY_ALREADY_REVOKED"


def test_a_key_without_the_inference_scope_is_refused(listener: model_api.ModelApiListener, cfg: Settings) -> None:  # noqa: F811
    manage_only = model_api_keys.create_key("admin tool", ["manage"], cfg, actor="test")["key"]
    status, _, body = call(listener, "GET", "/v1/models", key=manage_only)
    assert status == 403
    assert json.loads(body)["error"]["mucaro_status"] == "ERROR_MODEL_API_KEY_SCOPE"


def test_requests_from_web_pages_on_other_sites_and_under_other_host_names_are_refused(listener: model_api.ModelApiListener, key: str) -> None:
    own = f"http://127.0.0.1:{listener.port}"
    assert call(listener, "GET", "/v1/models", key=key, headers={"Origin": own})[0] == 200
    for headers in ({"Origin": "https://evil.example"}, {"Origin": "null"}, {"Sec-Fetch-Site": "cross-site"}, {"Origin": "http://localhost:3000"}):
        for method, path, body in (("GET", "/v1/models", None), ("POST", "/v1/chat/completions", CHAT)):
            status, reply_headers, raw = call(listener, method, path, body, key=key, headers=headers)
            assert status == 403, headers
            assert json.loads(raw)["error"]["mucaro_status"] == "ERROR_MODEL_API_CROSS_SITE"
            assert "access-control-allow-origin" not in reply_headers
    # A page on another domain that points its name at 127.0.0.1 still sends its own name in Host.
    status, _, raw = call(listener, "GET", "/v1/models", key=key, headers={"Host": f"evil.example:{listener.port}"})
    assert status == 403
    assert json.loads(raw)["error"]["mucaro_status"] == "ERROR_MODEL_API_HOST_NOT_ALLOWED"
    # A preflight carries no key, so it is refused before any route is reached.
    assert call(listener, "OPTIONS", "/v1/chat/completions", headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"})[0] == 403


# --- keys -----------------------------------------------------------------------------------------------------


def test_the_key_file_is_private_and_never_holds_a_secret(cfg: Settings) -> None:  # noqa: F811
    created = model_api_keys.create_key("editor", cfg=cfg, actor="test")
    key = created["key"]
    prefix, key_id, secret = key.split("-", 2)
    assert prefix == "mk" and len(key_id) == 12 and len(secret) == 43
    assert "secret" not in json.dumps(created["record"]) and secret not in json.dumps(created["record"])

    path = model_api_keys.keys_path(cfg)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    stored = path.read_text(encoding="utf-8")
    assert secret not in stored and key not in stored
    listed = model_api_keys.list_keys(cfg)["keys"]
    assert [row["name"] for row in listed] == ["editor"]
    assert all("secret" not in name for row in listed for name in row)

    assert model_api_keys.verify_key(key, cfg)["id"] == key_id
    assert wait_until(lambda: model_api_keys.list_keys(cfg)["keys"][0]["last_used_at"] is not None, 2)
    model_api_keys.revoke_key(key_id, cfg, actor="test")
    assert model_api_keys.verify_key(key, cfg) is None

    audit = [event for event in load_governance_events(cfg) if event["event"].startswith("MODEL_API_KEY_")]
    assert [event["event"] for event in audit] == ["MODEL_API_KEY_CREATED", "MODEL_API_KEY_REVOKED"]
    assert all(event["details"] == {"key_id": key_id, "name": "editor", "scopes": ["inference"]} for event in audit)
    assert secret not in json.dumps(audit)


def test_key_names_and_scopes_are_checked(cfg: Settings) -> None:  # noqa: F811
    model_api_keys.create_key("editor", cfg=cfg, actor="test")
    for name, scopes, status in (
        ("editor", None, "ERROR_MODEL_API_KEY_NAME_IN_USE"),
        ("", None, "ERROR_MODEL_API_KEY_NAME_INVALID"),
        ("bad\nname", None, "ERROR_MODEL_API_KEY_NAME_INVALID"),
        ("other", ["everything"], "ERROR_MODEL_API_KEY_SCOPE_UNKNOWN"),
    ):
        with pytest.raises(model_api_keys.ModelApiKeyError) as exc:
            model_api_keys.create_key(name, scopes, cfg, actor="test")
        assert exc.value.status == status
    with pytest.raises(model_api_keys.ModelApiKeyError) as exc:
        model_api_keys.revoke_key("000000000000", cfg, actor="test")
    assert exc.value.status == "ERROR_MODEL_API_KEY_NOT_FOUND"


def test_key_commands(cfg: Settings, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: F811
    assert cli_main(["model-api", "keys", "create", "--name", "editor"], cfg) == 0
    created = json.loads(capsys.readouterr().out)
    assert created["status"] == "MODEL_API_KEY_CREATED" and created["key"].startswith("mk-")
    assert cli_main(["model-api", "keys", "list"], cfg) == 0
    listed = capsys.readouterr().out
    assert created["record"]["id"] in listed and created["key"] not in listed
    assert cli_main(["model-api", "keys", "create", "--name", "editor"], cfg) == 2
    assert json.loads(capsys.readouterr().err)["status"] == "ERROR_MODEL_API_KEY_NAME_IN_USE"
    assert cli_main(["model-api", "keys", "revoke", created["record"]["id"]], cfg) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "MODEL_API_KEY_REVOKED"
    assert cli_main(["model-api", "status", "--port", "1"], cfg) == 0
    status = json.loads(capsys.readouterr().out)
    assert (status["status"], status["listening"], status["active_keys"]) == ("MODEL_API_STATUS", False, 0)


# --- endpoints ------------------------------------------------------------------------------------------------


def test_models_are_listed_from_the_store(listener: model_api.ModelApiListener, key: str) -> None:
    status, _, body = call(listener, "GET", "/v1/models", key=key)
    listing = json.loads(body)
    assert status == 200 and listing["object"] == "list"
    assert sorted(card["id"] for card in listing["data"]) == ["other:latest", "tiny:latest"]
    assert all(card["object"] == "model" and card["owned_by"] == "mucaro" and card["created"] > 0 for card in listing["data"])
    assert json.loads(call(listener, "GET", "/v1/models/tiny", key=key)[2])["id"] == "tiny:latest"
    status, _, body = call(listener, "GET", "/v1/models/absent", key=key)
    assert status == 404 and json.loads(body)["error"]["code"] == "model_not_found"


def test_chat_goes_to_the_engine_with_only_the_model_name_changed(listener: model_api.ModelApiListener, key: str, record: Path) -> None:  # noqa: F811
    request = {
        **CHAT,
        "model": "Tiny",
        "temperature": 0.25,
        "response_format": {"type": "json_schema", "json_schema": {"name": "x", "schema": {"type": "object"}}},
        "an_option_mucaro_does_not_know": {"kept": True},
    }
    status, headers, body = call(listener, "POST", "/v1/chat/completions", request, key=key)
    assert status == 200 and headers["content-type"].startswith("application/json")
    assert headers["x-content-type-options"] == "nosniff"
    assert json.loads(body)["choices"][0]["message"]["content"] == "Engine answer from tiny:latest (chunk_id=none)."

    (seen,) = requests_seen(record)
    assert seen["path"] == "/v1/chat/completions"
    assert seen["payload"] == {**request, "model": "tiny:latest"}
    (start,) = starts(record)
    assert option(start["argv"], "--alias") == "tiny:latest" and "--embeddings" not in start["argv"]


def test_a_streamed_chat_is_relayed_piece_by_piece_and_keeps_its_end_marker(listener: model_api.ModelApiListener, cfg: Settings, key: str) -> None:  # noqa: F811
    status, headers, body = call(listener, "POST", "/v1/chat/completions", {**CHAT, "stream": True}, key=key)
    assert status == 200 and headers["content-type"].startswith("text/event-stream")
    received = events(body)
    assert received[-1] == "[DONE]"
    pieces = [json.loads(event) for event in received[:-1]]
    text = "".join(choice["delta"]["content"] for piece in pieces for choice in piece["choices"])
    assert text == "Engine answer from tiny:latest (chunk_id=none)."
    assert pieces[-1]["usage"]["total_tokens"] == 16
    assert wait_until(lambda: [row["in_use"] for row in SCHEDULER.ps(cfg)["loaded"]] == [0])


def test_tools_reach_the_engine_and_its_tool_call_comes_back(listener: model_api.ModelApiListener, key: str, record: Path) -> None:  # noqa: F811
    tools = [{"type": "function", "function": {"name": "lookup", "description": "d", "parameters": {"type": "object", "properties": {}}}}]
    status, _, body = call(listener, "POST", "/v1/chat/completions", {**CHAT, "tools": tools, "tool_choice": "auto"}, key=key)
    assert status == 200
    assert json.loads(body)["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "lookup"
    assert requests_seen(record)[0]["payload"]["tools"] == tools


def test_completions_plain_and_streamed(listener: model_api.ModelApiListener, key: str, record: Path) -> None:  # noqa: F811
    status, _, body = call(listener, "POST", "/v1/completions", {"model": "tiny", "prompt": "Once"}, key=key)
    assert status == 200 and json.loads(body)["choices"][0]["text"] == "Engine completion from tiny:latest."
    status, _, body = call(listener, "POST", "/v1/completions", {"model": "tiny", "prompt": "Once", "stream": True}, key=key)
    received = events(body)
    assert status == 200 and received[-1] == "[DONE]"
    assert "".join(json.loads(event)["choices"][0]["text"] for event in received[:-1]) == "Engine completion from tiny:latest."
    assert [seen["path"] for seen in requests_seen(record)] == ["/v1/completions", "/v1/completions"]


def test_embeddings_are_served_by_an_embedding_model_only(listener: model_api.ModelApiListener, cfg: Settings, key: str, record: Path, tmp_path: Path) -> None:  # noqa: F811
    path = tmp_path / "downloads" / "embed.gguf"
    path.write_bytes(text_model("e"))
    import_model(str(path), "embed", cfg, capabilities=["embedding.generate"])

    status, _, body = call(listener, "POST", "/v1/embeddings", {"model": "embed", "input": ["one", "two"]}, key=key)
    reply = json.loads(body)
    assert status == 200 and [row["index"] for row in reply["data"]] == [0, 1] and reply["model"] == "embed:latest"
    assert "--embeddings" in starts(record)[0]["argv"]
    assert requests_seen(record)[0]["path"] == "/v1/embeddings"
    assert "embed:latest" in [card["id"] for card in json.loads(call(listener, "GET", "/v1/models", key=key)[2])["data"]]

    status, _, body = call(listener, "POST", "/v1/embeddings", {"model": "tiny", "input": "one"}, key=key)
    assert status == 400 and json.loads(body)["error"]["mucaro_status"] == "ERROR_MODEL_API_NOT_AN_EMBEDDING_MODEL"
    status, _, body = call(listener, "POST", "/v1/chat/completions", {**CHAT, "model": "embed"}, key=key)
    assert status == 400 and json.loads(body)["error"]["mucaro_status"] == "ERROR_MODEL_API_NOT_A_TEXT_MODEL"
    assert len(starts(record)) == 1


def test_bad_requests_are_refused_before_any_engine_starts(listener: model_api.ModelApiListener, key: str, record: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    for body, http_status, status in (
        ({**CHAT, "model": "absent"}, 404, "ERROR_MODEL_API_MODEL_NOT_FOUND"),
        ({**CHAT, "model": "../../etc/passwd"}, 404, "ERROR_MODEL_API_MODEL_NOT_FOUND"),
        ({"messages": []}, 400, "ERROR_MODEL_API_MODEL_REQUIRED"),
        ({**CHAT, "model": 7}, 400, "ERROR_MODEL_API_MODEL_REQUIRED"),
        (b"{not json", 400, "ERROR_MODEL_API_BODY_INVALID"),
        (b"[1, 2]", 400, "ERROR_MODEL_API_BODY_INVALID"),
    ):
        got, _, raw = call(listener, "POST", "/v1/chat/completions", body, key=key)
        assert (got, json.loads(raw)["error"]["mucaro_status"]) == (http_status, status), body
    monkeypatch.setenv(model_api.MAX_BODY_ENV, "300")
    got, _, raw = call(listener, "POST", "/v1/chat/completions", {**CHAT, "messages": [{"role": "user", "content": "x" * 400}]}, key=key)
    assert (got, json.loads(raw)["error"]["mucaro_status"]) == (413, "ERROR_MODEL_API_BODY_TOO_LARGE")
    got, _, raw = call(listener, "GET", "/v1/chat/completions", key=key)
    assert got == 405 and "error" in json.loads(raw)
    got, _, raw = call(listener, "GET", "/v1/no-such-route", key=key)
    assert got == 404 and json.loads(raw)["error"]["type"] == "not_found_error"
    assert starts(record) == []


def test_inference_policy_denial_precedes_any_engine_lease(listener: model_api.ModelApiListener, key: str, record: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    require = model_api.require_permission

    def deny(request, *, cfg):
        assert (request.capability, request.target, request.origin) == ("model.invoke", "builtin_engine", "agent")
        return require(request, cfg=cfg, distribution_channel="unsupported-test-channel")

    def no_lease(*_args, **_kwargs):
        pytest.fail("engine lease reached after permission denial")

    monkeypatch.setattr(model_api, "require_permission", deny)
    monkeypatch.setattr(model_api.model_scheduler, "lease", no_lease)
    status, _, raw = call(listener, "POST", "/v1/chat/completions", CHAT, key=key)
    assert (status, json.loads(raw)["error"]["mucaro_status"]) == (403, "ERROR_PERMISSION_DENIED")
    assert starts(record) == []


def test_an_error_from_the_engine_is_relayed_as_it_is(listener: model_api.ModelApiListener, key: str) -> None:
    status, _, body = call(listener, "POST", "/v1/chat/completions", {**CHAT, "mucaro_test_error": True}, key=key)
    assert status == 400
    assert json.loads(body)["error"]["message"] == "the engine did not like this request"


def test_the_mac_app_store_build_has_no_model_api(cfg: Settings, record: Path) -> None:  # noqa: F811
    with pytest.raises(model_api.ModelApiListenerError) as exc:
        model_api.start_listener(replace(cfg, distribution_channel="mac_app_store"), port=0)
    assert exc.value.status == "ERROR_MODEL_API_NOT_PERMITTED"


# --- the engine going away, and the caller going away ---------------------------------------------------------


def test_an_engine_that_dies_before_answering_is_started_again_once(listener: model_api.ModelApiListener, key: str, record: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setenv("FAKE_ENGINE_MODE", "crash_on_chat_once")
    status, _, body = call(listener, "POST", "/v1/chat/completions", CHAT, key=key)
    assert status == 200 and "Engine answer" in json.loads(body)["choices"][0]["message"]["content"]
    assert len(starts(record)) == 2


def test_an_engine_that_keeps_dying_is_reported_after_one_restart(listener: model_api.ModelApiListener, key: str, record: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setenv("FAKE_ENGINE_MODE", "crash_on_chat")
    for request in (CHAT, {**CHAT, "stream": True}):
        status, _, body = call(listener, "POST", "/v1/chat/completions", request, key=key)
        error = json.loads(body)["error"]
        assert (status, error["mucaro_status"], error["type"]) == (502, "ERROR_ENGINE_CRASHED", "server_error")
    assert len(starts(record)) == 4


def test_an_engine_that_dies_mid_answer_ends_the_stream_and_nothing_is_repeated(listener: model_api.ModelApiListener, cfg: Settings, key: str, record: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setenv("FAKE_ENGINE_MODE", "crash_mid_stream")
    status, _, body = call(listener, "POST", "/v1/chat/completions", {**CHAT, "stream": True}, key=key)
    received = events(body)
    assert status == 200
    assert json.loads(received[0])["choices"][0]["delta"]["content"] == "Engine an"
    assert "[DONE]" not in received
    assert json.loads(received[-1])["error"]["mucaro_status"] == "ERROR_ENGINE_CRASHED"
    assert len(starts(record)) == 1
    assert wait_until(lambda: all(row["in_use"] == 0 for row in SCHEDULER.ps(cfg)["loaded"]))


def test_a_caller_that_goes_away_gives_the_model_back(listener: model_api.ModelApiListener, cfg: Settings, key: str, record: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setenv("FAKE_ENGINE_MODE", "slow_stream")
    connection = http.client.HTTPConnection("127.0.0.1", listener.port, timeout=30)
    connection.request(
        "POST", "/v1/chat/completions", body=json.dumps({**CHAT, "stream": True}).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    response = connection.getresponse()
    assert response.status == 200
    assert b"Engine an" in response.read1(4096)
    assert [row["in_use"] for row in SCHEDULER.ps(cfg)["loaded"]] == [1]

    connection.sock.shutdown(socket.SHUT_RDWR)
    connection.close()

    assert wait_until(lambda: [row["in_use"] for row in SCHEDULER.ps(cfg)["loaded"]] == [0]), SCHEDULER.ps(cfg)
    assert wait_until(lambda: (record / "caller-gone").exists())


# --- the listener ---------------------------------------------------------------------------------------------


def test_the_listener_binds_loopback_only_and_reports_a_port_in_use(cfg: Settings, listener: model_api.ModelApiListener) -> None:  # noqa: F811
    assert listener.socket.getsockname()[0] == "127.0.0.1"
    assert model_api.listener_answers(listener.port)
    for host in ("0.0.0.0", "192.168.1.10", "example.com"):
        with pytest.raises(model_api.ModelApiListenerError) as exc:
            model_api.start_listener(cfg, port=0, host=host)
        assert exc.value.status == "ERROR_MODEL_API_BIND_NOT_LOOPBACK"
    with pytest.raises(model_api.ModelApiListenerError) as exc:
        model_api.start_listener(cfg, port=listener.port)
    assert exc.value.status == "ERROR_MODEL_API_PORT_UNAVAILABLE"
    port = listener.port
    listener.stop()
    assert not model_api.listener_answers(port)


@pytest.fixture()
def keep_terminate_handler() -> Iterator[None]:
    """`serve` installs a terminate handler; put this process's own one back afterwards."""
    previous = signal.getsignal(signal.SIGTERM)
    yield
    signal.signal(signal.SIGTERM, previous)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def test_serve_starts_the_model_api_only_when_asked_and_stops_it_afterwards(keep_terminate_handler: None, cfg: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: F811
    import uvicorn

    port = _free_port()
    seen: list[bool] = []
    monkeypatch.setattr(uvicorn, "run", lambda *_args, **_kwargs: seen.append(model_api.listener_answers(port)))
    monkeypatch.setattr(cli_module, "shutdown_engines", lambda: None)
    monkeypatch.delenv(model_api.ENABLE_ENV, raising=False)
    monkeypatch.setenv(model_api.PORT_ENV, str(port))

    assert cli_main(["serve"], cfg) == 0
    # A terminate signal must end `serve` through its cleanup, so engines are stopped, not left running.
    handler = signal.getsignal(signal.SIGTERM)
    assert handler is cli_module._exit_on_terminate
    with pytest.raises(SystemExit) as stopped:
        handler(signal.SIGTERM, None)
    assert stopped.value.code == 143
    assert seen == [False]

    assert cli_main(["serve", "--model-api"], cfg) == 0
    assert seen == [False, True]
    assert f"MODEL_API_LISTENING http://127.0.0.1:{port}/v1" in capsys.readouterr().err
    assert not model_api.listener_answers(port)

    monkeypatch.setenv(model_api.ENABLE_ENV, "1")
    assert cli_main(["serve"], cfg) == 0
    assert seen == [False, True, True]
    assert not model_api.listener_answers(port)

    assert cli_main(["serve", "--reload"], cfg) == 2
    assert "ERROR_MODEL_API_NOT_WITH_RELOAD" in capsys.readouterr().err
    assert len(seen) == 3


def test_serve_still_starts_mucaro_when_the_model_api_port_is_taken(keep_terminate_handler: None, cfg: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: F811
    import uvicorn

    ran: list[int] = []
    monkeypatch.setattr(uvicorn, "run", lambda *_args, **_kwargs: ran.append(1))
    monkeypatch.setattr(cli_module, "shutdown_engines", lambda: None)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen(1)
        assert cli_main(["serve", "--model-api", "--model-api-port", str(taken.getsockname()[1])], cfg) == 0
    assert ran == [1]
    assert "ERROR_MODEL_API_PORT_UNAVAILABLE" in capsys.readouterr().err


# --- the negative gate: what the model API cannot reach ---------------------------------------------------------

# Every Mucaro module the model API loads, directly or through another module. A new entry here is a decision:
# nothing that reads or writes sources, memory, tools, conversations, retrieval or the database may be added.
ALLOWED_MODULES = frozenset(
    {
        "auth", "capability_policy", "config", "contracts", "distribution_policy", "error_categories", "gguf_meta",
        "governance_audit", "http_guards", "local_tools", "model_api", "model_api_keys", "model_api_ollama", "model_engine",
        "model_scheduler", "model_store", "permission_engine", "permissions", "utils",
    }
)
# Modules that do hold those things. None may be loaded, and each must exist, so this list cannot go stale unseen.
FORBIDDEN_MODULES = frozenset(
    {
        "db", "ingestion", "retrieval", "semantic_store", "services", "main", "model_router", "work_runs", "web_browsing",
        "schedules", "model_download",
    }
)


def test_the_model_api_has_exactly_its_listed_routes(cfg: Settings) -> None:  # noqa: F811
    app = model_api.create_model_api(cfg)
    live = {(method, route.path) for route in app.routes for method in getattr(route, "methods", set()) - {"HEAD"}}
    assert live == set(model_api.ROUTES)
    assert all(path == "/health" or path.startswith(("/v1/", "/api/")) for _, path in live)


def test_the_model_api_loads_no_module_that_holds_sources_memory_tools_or_conversations() -> None:
    program = (
        "import json, sys\n"
        "import backend.app.model_api\n"
        "print(json.dumps(sorted(name.split('backend.app.', 1)[1] for name in sys.modules if name.startswith('backend.app.'))))\n"
    )
    done = subprocess.run([sys.executable, "-c", program], capture_output=True, text=True, check=True, cwd=Path(__file__).resolve().parents[2])
    loaded = set(json.loads(done.stdout))
    assert loaded == set(ALLOWED_MODULES), sorted(loaded ^ set(ALLOWED_MODULES))
    app_dir = Path(__file__).resolve().parents[1] / "app"
    assert all((app_dir / f"{name}.py").is_file() for name in FORBIDDEN_MODULES)
    assert not loaded & FORBIDDEN_MODULES
    assert "sqlite3" not in json.loads(
        subprocess.run(
            [sys.executable, "-c", "import json, sys\nimport backend.app.model_api\nprint(json.dumps(sorted(sys.modules)))\n"],
            capture_output=True, text=True, check=True, cwd=Path(__file__).resolve().parents[2],
        ).stdout
    )
