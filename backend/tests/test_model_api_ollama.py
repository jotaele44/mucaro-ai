"""Ollama-format endpoints of the model API (SD-016, part 2).

Same arrangement as `test_model_api.py`: the real listener, real HTTP, and `fake_llama_server.py` behind it. These
tests establish how a request in Ollama's format is admitted, rewritten for the engine and answered in Ollama's
format; they say nothing about what a model answers.
"""
from __future__ import annotations

import http.client
import json
import os
import socket
from pathlib import Path
from typing import Any

import pytest

from backend.app import model_api, model_api_keys
from backend.app.config import Settings
from backend.app.governance_audit import load_governance_events
from backend.app.model_scheduler import SCHEDULER
from backend.app.model_store import import_model, list_models
from backend.tests.test_model_api import call, key, listener, wait_until  # noqa: F401 (fixtures)
from backend.tests.test_model_engine import cfg, record, requests_seen, starts  # noqa: F401 (fixtures)
from backend.tests.test_model_store import text_model

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the fake engine is a POSIX shell wrapper")

CHAT = {"model": "tiny", "messages": [{"role": "user", "content": "Say something."}]}
ANSWER = "Engine answer from tiny:latest (chunk_id=none)."


def lines(raw: bytes) -> list[dict[str, Any]]:
    return [json.loads(line) for line in raw.decode("utf-8").splitlines() if line.strip()]


@pytest.fixture()
def manage_key(cfg: Settings) -> str:  # noqa: F811
    return model_api_keys.create_key("admin tool", ["manage"], cfg, actor="test")["key"]


# --- who may call, and how a refusal looks --------------------------------------------------------------------


def test_every_ollama_route_needs_a_key_and_refuses_in_ollamas_shape(listener: model_api.ModelApiListener, key: str) -> None:  # noqa: F811
    for method, path in sorted(model_api.ROUTES):
        if not path.startswith("/api/"):
            continue
        status, headers, body = call(listener, method, path, {} if method != "GET" else None)
        assert status == 401, path
        assert headers["www-authenticate"] == "Bearer"
        assert json.loads(body)["mucaro_status"] == "ERROR_MODEL_API_KEY_INVALID" and isinstance(json.loads(body)["error"], str)

    status, _, body = call(listener, "GET", "/api/no-such-route", key=key)
    assert status == 404 and isinstance(json.loads(body)["error"], str)
    status, _, body = call(listener, "POST", "/api/chat", b"{not json", key=key)
    assert (status, json.loads(body)["mucaro_status"]) == (400, "ERROR_MODEL_API_BODY_INVALID")
    status, _, body = call(listener, "POST", "/api/chat", {**CHAT, "model": "absent"}, key=key)
    assert status == 404 and "absent" in json.loads(body)["error"]
    # The OpenAI side keeps its own shape.
    assert isinstance(json.loads(call(listener, "GET", "/v1/models")[2])["error"], dict)


def test_changing_the_store_needs_the_manage_scope_and_nothing_else_accepts_it(
    listener: model_api.ModelApiListener, cfg: Settings, key: str, manage_key: str  # noqa: F811
) -> None:
    copy = {"source": "tiny", "destination": "tiny-copy"}
    for method, path, body in (("POST", "/api/copy", copy), ("DELETE", "/api/delete", {"model": "other"})):
        status, _, raw = call(listener, method, path, body, key=key)
        assert (status, json.loads(raw)["mucaro_status"]) == (403, "ERROR_MODEL_API_KEY_SCOPE"), path
    assert sorted(row["ref"] for row in list_models(cfg)["models"]) == ["other:latest", "tiny:latest"]

    for method, path, body in (("GET", "/api/tags", None), ("POST", "/api/chat", CHAT), ("POST", "/api/show", {"model": "tiny"})):
        assert call(listener, method, path, body, key=manage_key)[0] == 403, path

    assert (call(listener, "POST", "/api/copy", copy, key=manage_key)[0], call(listener, "DELETE", "/api/delete", {"model": "other"}, key=manage_key)[0]) == (200, 200)
    assert sorted(row["ref"] for row in list_models(cfg)["models"]) == ["tiny-copy:latest", "tiny:latest"]
    key_id = manage_key.split("-")[1]
    recorded = [(event["event"], event["actor"]) for event in load_governance_events(cfg) if event["event"] in {"MODEL_COPIED", "MODEL_REMOVED"}]
    assert recorded == [("MODEL_COPIED", f"model_api:{key_id}"), ("MODEL_REMOVED", f"model_api:{key_id}")]

    status, _, raw = call(listener, "POST", "/api/copy", copy, key=manage_key)
    assert (status, json.loads(raw)["mucaro_status"]) == (400, "ERROR_MODEL_EXISTS")
    assert call(listener, "POST", "/api/copy", {"source": "absent", "destination": "x"}, key=manage_key)[0] == 404
    assert call(listener, "DELETE", "/api/delete", {"model": "absent"}, key=manage_key)[0] == 404
    assert call(listener, "POST", "/api/copy", {"source": "tiny"}, key=manage_key)[0] == 400


def test_downloading_creating_and_uploading_are_refused(listener: model_api.ModelApiListener, cfg: Settings, key: str, manage_key: str) -> None:  # noqa: F811
    both = model_api_keys.create_key("both", ["inference", "manage"], cfg, actor="test")["key"]
    for path, status_name in (
        ("/api/pull", "ERROR_MODEL_API_PULL_NOT_AVAILABLE"),
        ("/api/create", "ERROR_MODEL_API_CREATE_NOT_AVAILABLE"),
        ("/api/push", "ERROR_MODEL_API_PUSH_NOT_AVAILABLE"),
    ):
        for presented in (key, both):
            status, _, raw = call(listener, "POST", path, {"model": "hf.co/org/repo"}, key=presented)
            assert (status, json.loads(raw)["mucaro_status"]) == (501, status_name)
    assert sorted(row["ref"] for row in list_models(cfg)["models"]) == ["other:latest", "tiny:latest"]


# --- what is in the store and what is loaded ------------------------------------------------------------------


def test_version_tags_show_and_ps(listener: model_api.ModelApiListener, cfg: Settings, key: str, record: Path) -> None:  # noqa: F811
    status, _, raw = call(listener, "GET", "/api/version", key=key)
    assert status == 200 and isinstance(json.loads(raw)["version"], str)

    models = json.loads(call(listener, "GET", "/api/tags", key=key)[2])["models"]
    assert [row["name"] for row in models] == ["other:latest", "tiny:latest"]
    tiny = models[1]
    assert tiny["model"] == "tiny:latest" and tiny["size"] > 0 and tiny["modified_at"]
    assert len(tiny["digest"]) == 64 and tiny["details"]["format"] == "gguf"

    for body in ({"model": "tiny"}, {"name": "tiny:latest"}):
        status, _, raw = call(listener, "POST", "/api/show", body, key=key)
        shown = json.loads(raw)
        assert status == 200 and shown["capabilities"] == ["completion"] and shown["details"]["format"] == "gguf"
    assert call(listener, "POST", "/api/show", {}, key=key)[0] == 400

    assert json.loads(call(listener, "GET", "/api/ps", key=key)[2]) == {"models": []}
    assert starts(record) == []
    assert call(listener, "POST", "/api/chat", {**CHAT, "stream": False}, key=key)[0] == 200
    loaded = json.loads(call(listener, "GET", "/api/ps", key=key)[2])["models"]
    assert [row["name"] for row in loaded] == ["tiny:latest"]
    assert loaded[0]["digest"] == tiny["digest"] and loaded[0]["context_length"] > 0 and loaded[0]["expires_at"].endswith("Z")


def test_an_empty_request_loads_the_model_and_keep_alive_zero_unloads_it(listener: model_api.ModelApiListener, cfg: Settings, key: str, record: Path) -> None:  # noqa: F811
    status, _, raw = call(listener, "POST", "/api/generate", {"model": "tiny"}, key=key)
    reply = json.loads(raw)
    assert (status, reply["done"], reply["done_reason"], reply["response"]) == (200, True, "load", "")
    assert [row["model"] for row in SCHEDULER.ps(cfg)["loaded"]] == ["tiny:latest"] and requests_seen(record) == []

    status, _, raw = call(listener, "POST", "/api/chat", {"model": "tiny", "messages": [], "keep_alive": 0}, key=key)
    assert (status, json.loads(raw)["done_reason"]) == (200, "unload")
    assert SCHEDULER.ps(cfg)["loaded"] == []
    assert json.loads(call(listener, "POST", "/api/generate", {"model": "tiny", "keep_alive": "0s"}, key=key)[2])["done_reason"] == "unload"
    assert len(starts(record)) == 1


# --- chat ---------------------------------------------------------------------------------------------------


def test_chat_streams_lines_by_default_and_ends_with_one_closing_line(listener: model_api.ModelApiListener, cfg: Settings, key: str, record: Path) -> None:  # noqa: F811
    status, headers, raw = call(listener, "POST", "/api/chat", CHAT, key=key)
    received = lines(raw)
    assert status == 200 and headers["content-type"].startswith("application/x-ndjson")
    assert len(received) > 3
    assert all(line["model"] == "tiny:latest" and line["created_at"].endswith("Z") for line in received)
    assert [line["done"] for line in received] == [False] * (len(received) - 1) + [True]
    assert all(line["message"]["role"] == "assistant" for line in received)
    assert "".join(line["message"]["content"] for line in received) == ANSWER
    last = received[-1]
    assert (last["done_reason"], last["prompt_eval_count"], last["eval_count"], last["message"]["content"]) == ("stop", 11, 5, "")
    assert last["total_duration"] > 0 and last["load_duration"] == 0

    sent = requests_seen(record)[0]
    assert sent["path"] == "/v1/chat/completions"
    assert sent["payload"] == {"model": "tiny:latest", "messages": [{"role": "user", "content": "Say something."}], "stream": True, "stream_options": {"include_usage": True}}
    assert wait_until(lambda: all(row["in_use"] == 0 for row in SCHEDULER.ps(cfg)["loaded"]))


def test_chat_in_one_piece_and_how_options_and_format_reach_the_engine(listener: model_api.ModelApiListener, key: str, record: Path) -> None:  # noqa: F811
    schema = {"type": "object", "properties": {"city": {"type": "string"}}}
    request = {
        **CHAT,
        "stream": False,
        "format": schema,
        "keep_alive": "10m",
        "think": False,
        "options": {"temperature": 0.2, "top_k": 30, "seed": 7, "stop": ["END"], "num_predict": 64, "num_ctx": 8192, "num_gpu": 1, "top_p": None},
    }
    status, headers, raw = call(listener, "POST", "/api/chat", request, key=key)
    reply = json.loads(raw)
    assert status == 200 and headers["content-type"].startswith("application/json")
    assert reply["message"] == {"role": "assistant", "content": ANSWER}
    assert (reply["model"], reply["done"], reply["done_reason"], reply["prompt_eval_count"], reply["eval_count"]) == ("tiny:latest", True, "stop", 11, 5)

    assert requests_seen(record)[0]["payload"] == {
        "model": "tiny:latest",
        "messages": [{"role": "user", "content": "Say something."}],
        "stream": False,
        "temperature": 0.2,
        "top_k": 30,
        "seed": 7,
        "stop": ["END"],
        "max_tokens": 64,
        "response_format": {"type": "json_schema", "json_schema": {"name": "response", "schema": schema}},
    }
    call(listener, "POST", "/api/chat", {**CHAT, "stream": False, "format": "json", "options": {"num_predict": -1}}, key=key)
    assert requests_seen(record)[1]["payload"] == {"model": "tiny:latest", "messages": CHAT["messages"], "stream": False, "response_format": {"type": "json_object"}}

    for bad in ({"format": "yaml"}, {"options": "fast"}, {"messages": "hello"}, {"messages": [{"role": "robot", "content": "x"}]}, {"tools": "all"}):
        status, _, raw = call(listener, "POST", "/api/chat", {**CHAT, **bad}, key=key)
        assert (status, json.loads(raw)["mucaro_status"]) == (400, "ERROR_MODEL_API_BODY_INVALID"), bad
    status, _, raw = call(listener, "POST", "/api/chat", {"model": "tiny", "messages": [{"role": "user", "content": "x", "images": ["aGk="]}]}, key=key)
    assert (status, json.loads(raw)["mucaro_status"]) == (501, "ERROR_MODEL_API_IMAGES_NOT_SUPPORTED")
    assert len(requests_seen(record)) == 2


def test_tool_calls_go_out_and_come_back_in_ollamas_shape(listener: model_api.ModelApiListener, key: str, record: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    tools = [{"type": "function", "function": {"name": "weather", "parameters": {"type": "object", "properties": {"city": {"type": "string"}}}}}]
    history = [
        {"role": "user", "content": "Weather in Ponce and Yauco?"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"function": {"name": "weather", "arguments": {"city": "Ponce"}}},
            {"function": {"name": "clock", "arguments": {}}},
        ]},
        {"role": "tool", "tool_name": "clock", "content": "noon"},
        {"role": "tool", "content": "sunny"},
    ]
    status, _, raw = call(listener, "POST", "/api/chat", {"model": "tiny", "messages": history, "tools": tools, "stream": False}, key=key)
    reply = json.loads(raw)
    assert status == 200
    assert reply["message"] == {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "weather", "arguments": {}}}]}

    sent = requests_seen(record)[0]["payload"]
    assert sent["tools"] == tools
    assert sent["messages"][1] == {"role": "assistant", "content": None, "tool_calls": [
        {"id": "call_1", "type": "function", "function": {"name": "weather", "arguments": '{"city": "Ponce"}'}},
        {"id": "call_2", "type": "function", "function": {"name": "clock", "arguments": "{}"}},
    ]}
    assert sent["messages"][2:] == [{"role": "tool", "content": "noon", "tool_call_id": "call_2"}, {"role": "tool", "content": "sunny", "tool_call_id": "call_1"}]

    # A stream was asked for and the engine answered in one piece: the caller still gets lines.
    received = lines(call(listener, "POST", "/api/chat", {**CHAT, "tools": tools}, key=key)[2])
    assert [line["done"] for line in received] == [False, True]
    assert received[0]["message"]["tool_calls"] == [{"function": {"name": "weather", "arguments": {}}}]
    assert received[1]["done_reason"] == "stop" and received[1]["eval_count"] == 5

    SCHEDULER.shutdown()
    SCHEDULER.reopen()
    monkeypatch.setenv("FAKE_ENGINE_MODE", "stream_tools")
    received = lines(call(listener, "POST", "/api/chat", {**CHAT, "tools": tools}, key=key)[2])
    assert [line["done"] for line in received] == [False, True]
    assert received[0]["message"] == {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "weather", "arguments": {"city": "Ponce"}}}]}


# --- generate and embed -------------------------------------------------------------------------------------


def test_generate_uses_the_chat_template_unless_raw_is_asked_for(listener: model_api.ModelApiListener, key: str, record: Path) -> None:  # noqa: F811
    request = {"model": "tiny", "prompt": "Say something.", "system": "Be brief.", "options": {"temperature": 0}}
    received = lines(call(listener, "POST", "/api/generate", request, key=key)[2])
    assert "".join(line["response"] for line in received) == ANSWER and "message" not in received[0]
    assert [line["done"] for line in received] == [False] * (len(received) - 1) + [True]
    assert (received[-1]["done_reason"], received[-1]["eval_count"]) == ("stop", 5)

    status, _, raw = call(listener, "POST", "/api/generate", {**request, "stream": False, "tools": [{"function": {"name": "x"}}]}, key=key)
    assert status == 200 and json.loads(raw)["response"] == ANSWER and json.loads(raw)["done"] is True

    status, _, raw = call(listener, "POST", "/api/generate", {"model": "tiny", "prompt": "Once", "raw": True, "stream": False}, key=key)
    assert status == 200 and json.loads(raw)["response"] == "Engine completion from tiny:latest."
    received = lines(call(listener, "POST", "/api/generate", {"model": "tiny", "prompt": "Once", "raw": True}, key=key)[2])
    assert "".join(line["response"] for line in received) == "Engine completion from tiny:latest." and received[-1]["done"] is True

    seen = requests_seen(record)
    assert [row["path"] for row in seen] == ["/v1/chat/completions", "/v1/chat/completions", "/v1/completions", "/v1/completions"]
    assert seen[0]["payload"]["messages"] == [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "Say something."}]
    assert seen[0]["payload"]["temperature"] == 0 and "tools" not in seen[1]["payload"]
    assert seen[2]["payload"] == {"model": "tiny:latest", "prompt": "Once", "stream": False}

    for bad, status_name in (({"suffix": "end"}, "ERROR_MODEL_API_SUFFIX_NOT_SUPPORTED"), ({"images": ["aGk="]}, "ERROR_MODEL_API_IMAGES_NOT_SUPPORTED")):
        status, _, raw = call(listener, "POST", "/api/generate", {**request, **bad}, key=key)
        assert (status, json.loads(raw)["mucaro_status"]) == (501, status_name)
    assert len(requests_seen(record)) == 4


def test_embed_is_served_by_an_embedding_model_only(listener: model_api.ModelApiListener, cfg: Settings, key: str, record: Path, tmp_path: Path) -> None:  # noqa: F811
    path = tmp_path / "downloads" / "embed.gguf"
    path.write_bytes(text_model("e"))
    import_model(str(path), "embed", cfg, capabilities=["embedding.generate"])

    status, _, raw = call(listener, "POST", "/api/embed", {"model": "embed", "input": ["one", "two"]}, key=key)
    reply = json.loads(raw)
    assert status == 200 and reply["model"] == "embed:latest" and reply["prompt_eval_count"] == 3
    assert reply["embeddings"] == [[0.25, -0.5, 0.0], [0.25, -0.5, 1.0]]
    assert json.loads(call(listener, "POST", "/api/embed", {"model": "embed", "input": "one"}, key=key)[2])["embeddings"] == [[0.25, -0.5, 0.0]]
    assert requests_seen(record)[0] == {"pid": requests_seen(record)[0]["pid"], "path": "/v1/embeddings", "payload": {"model": "embed:latest", "input": ["one", "two"]}}
    assert json.loads(call(listener, "POST", "/api/show", {"model": "embed"}, key=key)[2])["capabilities"] == ["embedding"]

    status, _, raw = call(listener, "POST", "/api/embed", {"model": "tiny", "input": "one"}, key=key)
    assert (status, json.loads(raw)["mucaro_status"]) == (400, "ERROR_MODEL_API_NOT_AN_EMBEDDING_MODEL")
    status, _, raw = call(listener, "POST", "/api/chat", {**CHAT, "model": "embed"}, key=key)
    assert (status, json.loads(raw)["mucaro_status"]) == (400, "ERROR_MODEL_API_NOT_A_TEXT_MODEL")
    assert call(listener, "POST", "/api/embed", {"model": "embed", "input": [1, 2]}, key=key)[0] == 400
    assert len(starts(record)) == 1


# --- when things go wrong -----------------------------------------------------------------------------------


def test_permission_denial_comes_before_any_engine(listener: model_api.ModelApiListener, key: str, record: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    require = model_api.require_permission
    monkeypatch.setattr(model_api, "require_permission", lambda request, **kwargs: require(request, distribution_channel="unsupported-test-channel", **kwargs))
    for path, body in (("/api/chat", CHAT), ("/api/generate", {"model": "tiny", "prompt": "x"}), ("/api/generate", {"model": "tiny"})):
        status, _, raw = call(listener, "POST", path, body, key=key)
        assert (status, json.loads(raw)["mucaro_status"]) == (403, "ERROR_PERMISSION_DENIED"), path
    assert starts(record) == []


def test_an_engine_refusal_keeps_its_status_and_message(listener: model_api.ModelApiListener, key: str, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setattr("backend.app.model_api_ollama._chat_request", lambda ref, payload, messages, stream: {"model": ref, "messages": messages, "stream": stream, "mucaro_test_error": True})
    for stream in (False, True):
        status, _, raw = call(listener, "POST", "/api/chat", {**CHAT, "stream": stream}, key=key)
        assert (status, json.loads(raw)) == (400, {"error": "the engine did not like this request", "mucaro_status": "ERROR_ENGINE_REFUSED_REQUEST"})


def test_an_engine_that_dies_is_restarted_once_before_the_answer_and_never_during_it(
    listener: model_api.ModelApiListener, cfg: Settings, key: str, record: Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    monkeypatch.setenv("FAKE_ENGINE_MODE", "crash_on_chat_once")
    received = lines(call(listener, "POST", "/api/chat", CHAT, key=key)[2])
    assert "".join(line["message"]["content"] for line in received) == ANSWER and len(starts(record)) == 2

    SCHEDULER.shutdown()
    SCHEDULER.reopen()
    monkeypatch.setenv("FAKE_ENGINE_MODE", "crash_on_chat")
    status, _, raw = call(listener, "POST", "/api/chat", CHAT, key=key)
    assert (status, json.loads(raw)["mucaro_status"]) == (502, "ERROR_ENGINE_CRASHED") and len(starts(record)) == 4

    SCHEDULER.shutdown()
    SCHEDULER.reopen()
    monkeypatch.setenv("FAKE_ENGINE_MODE", "crash_mid_stream")
    status, _, raw = call(listener, "POST", "/api/chat", CHAT, key=key)
    received = lines(raw)
    assert status == 200 and received[0]["message"]["content"] == "Engine an" and received[0]["done"] is False
    assert received[-1] == {"error": "The model engine stopped before the answer was complete.", "mucaro_status": "ERROR_ENGINE_CRASHED"}
    assert not any(line.get("done") for line in received) and len(starts(record)) == 5
    assert wait_until(lambda: all(row["in_use"] == 0 for row in SCHEDULER.ps(cfg)["loaded"]))


def test_a_caller_that_goes_away_gives_the_model_back_and_a_model_in_use_is_not_deleted(
    listener: model_api.ModelApiListener, cfg: Settings, key: str, manage_key: str, record: Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    monkeypatch.setenv("FAKE_ENGINE_MODE", "slow_stream")
    connection = http.client.HTTPConnection("127.0.0.1", listener.port, timeout=30)
    connection.request("POST", "/api/chat", body=json.dumps(CHAT).encode(), headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    response = connection.getresponse()
    assert response.status == 200
    assert json.loads(response.readline())["message"]["content"] == "Engine an"
    assert [row["in_use"] for row in SCHEDULER.ps(cfg)["loaded"]] == [1]

    status, _, raw = call(listener, "DELETE", "/api/delete", {"model": "tiny"}, key=manage_key)
    assert (status, json.loads(raw)["mucaro_status"]) == (409, "ERROR_ENGINE_BUSY")
    assert "tiny:latest" in [row["ref"] for row in list_models(cfg)["models"]]

    connection.sock.shutdown(socket.SHUT_RDWR)
    connection.close()
    assert wait_until(lambda: [row["in_use"] for row in SCHEDULER.ps(cfg)["loaded"]] == [0]), SCHEDULER.ps(cfg)
    assert wait_until(lambda: (record / "caller-gone").exists())

    # Loaded but idle: it is unloaded first, then deleted.
    assert call(listener, "DELETE", "/api/delete", {"model": "tiny"}, key=manage_key)[0] == 200
    assert SCHEDULER.ps(cfg)["loaded"] == [] and "tiny:latest" not in [row["ref"] for row in list_models(cfg)["models"]]
