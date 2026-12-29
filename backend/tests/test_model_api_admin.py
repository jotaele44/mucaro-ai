"""Settings routes for the model API (SD-016, part 3): the on/off switch and the keys, on Mucaro's own API.

The listener these routes start is the real one, on a free loopback port.
"""
from __future__ import annotations

import json
import os
import socket
import stat
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app import cli as cli_module
from backend.app import model_api, model_api_keys, model_api_settings
from backend.app.cli import main as cli_main
from backend.app.config import Settings
from backend.app.governance_audit import load_governance_events
from backend.app.main import create_app
from backend.app.model_scheduler import SCHEDULER
from backend.app.tools import TOOL_REGISTRY
from backend.tests.test_model_api import call, keep_terminate_handler  # noqa: F401 (fixture)
from backend.tests.test_model_engine import cfg, record  # noqa: F401 (fixtures)

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the fake engine is a POSIX shell wrapper")

TOKEN = "operator-token-for-this-test-0123456789"
AUTH = {"X-Mucaro-Token": TOKEN}


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture()
def guarded(cfg: Settings, monkeypatch: pytest.MonkeyPatch) -> Iterator[Settings]:  # noqa: F811
    monkeypatch.delenv(model_api.ENABLE_ENV, raising=False)
    monkeypatch.delenv(model_api_settings.RELOAD_ENV, raising=False)
    monkeypatch.setenv(model_api.PORT_ENV, str(free_port()))
    yield replace(cfg, operator_token=TOKEN)
    model_api.CONTROL.stop()


@pytest.fixture()
def mucaro(guarded: Settings) -> TestClient:
    return TestClient(create_app(guarded))


def test_every_settings_route_needs_the_operator_token_and_a_model_api_key_does_not_open_them(mucaro: TestClient, guarded: Settings) -> None:
    key = model_api_keys.create_key("an app", ["inference", "manage"], guarded, actor="test")["key"]
    requests = (
        ("GET", "/model-api", None),
        ("PUT", "/model-api", {"enabled": True}),
        ("POST", "/model-api/keys", {"name": "x"}),
        ("DELETE", "/model-api/keys/000000000000", None),
    )
    for headers in ({}, {"X-Mucaro-Token": key}, {"Authorization": f"Bearer {key}"}, {"X-Mucaro-Token": "wrong"}):
        for method, path, body in requests:
            assert mucaro.request(method, path, json=body, headers=headers).status_code == 401, (method, path, headers)
    assert model_api.CONTROL.status()["listening"] is False
    assert [row["name"] for row in model_api_keys.list_keys(guarded)["keys"]] == ["an app"]
    assert not any("model_api" in name or "model-api" in name for name in TOOL_REGISTRY)


def test_the_switch_starts_and_stops_the_listener_and_is_saved(mucaro: TestClient, guarded: Settings) -> None:
    port = model_api.configured_port()
    before = mucaro.get("/model-api", headers=AUTH).json()
    assert (before["status"], before["listening"], before["enabled"], before["port"], before["available"], before["keys"]) == (
        "MODEL_API_OFF", False, False, port, True, [],
    )
    assert not model_api_settings.settings_path(guarded).exists()

    on = mucaro.put("/model-api", json={"enabled": True}, headers=AUTH)
    state = on.json()
    assert on.status_code == 200 and (state["status"], state["listening"], state["enabled"], state["port"]) == ("MODEL_API_LISTENING", True, True, port)
    assert (state["openai_base_url"], state["ollama_base_url"]) == (f"http://127.0.0.1:{port}/v1", f"http://127.0.0.1:{port}")
    assert model_api.listener_answers(port)
    saved = model_api_settings.settings_path(guarded)
    assert json.loads(saved.read_text(encoding="utf-8")) == {"schema_version": "mucaro-model-api-settings/1.0", "enabled": True, "port": port}
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600

    # Asking again changes nothing; another port moves the listener.
    assert mucaro.put("/model-api", json={"enabled": True}, headers=AUTH).json()["port"] == port
    other = free_port()
    assert mucaro.put("/model-api", json={"enabled": True, "port": other}, headers=AUTH).json()["port"] == other
    assert model_api.listener_answers(other) and not model_api.listener_answers(port)

    off = mucaro.put("/model-api", json={"enabled": False}, headers=AUTH).json()
    assert (off["status"], off["listening"], off["enabled"], off["port"]) == ("MODEL_API_OFF", False, False, other)
    assert not model_api.listener_answers(other)
    events = [(event["event"], event["actor"], event["details"]["port"]) for event in load_governance_events(guarded) if event["event"].startswith("MODEL_API_")]
    assert events == [("MODEL_API_ENABLED", "api", port), ("MODEL_API_ENABLED", "api", other), ("MODEL_API_DISABLED", "api", other)]

    for bad in ({"enabled": True, "port": 80}, {"enabled": True, "port": 70000}, {"port": 12000}, {"enabled": "yes please"}):
        assert mucaro.put("/model-api", json=bad, headers=AUTH).status_code == 422, bad


def test_switching_off_leaves_loaded_models_loaded(mucaro: TestClient, guarded: Settings) -> None:
    key = mucaro.post("/model-api/keys", json={"name": "an app"}, headers=AUTH).json()["key"]
    port = mucaro.put("/model-api", json={"enabled": True}, headers=AUTH).json()["port"]
    listener = model_api.CONTROL.start(guarded, port=port)
    chat = {"model": "tiny", "messages": [{"role": "user", "content": "Say something."}], "stream": False}
    assert call(listener, "POST", "/api/chat", chat, key=key)[0] == 200
    assert [row["model"] for row in SCHEDULER.ps(guarded)["loaded"]] == ["tiny:latest"]
    mucaro.put("/model-api", json={"enabled": False}, headers=AUTH)
    assert [row["model"] for row in SCHEDULER.ps(guarded)["loaded"]] == ["tiny:latest"]


def test_a_start_that_fails_is_reported_and_changes_nothing_saved(mucaro: TestClient, guarded: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen(1)
        busy = int(taken.getsockname()[1])
        refused = mucaro.put("/model-api", json={"enabled": True, "port": busy}, headers=AUTH)
        assert (refused.status_code, refused.json()["detail"]["status"]) == (409, "ERROR_MODEL_API_PORT_UNAVAILABLE")
        state = mucaro.get("/model-api", headers=AUTH).json()
        assert (state["listening"], state["enabled"], state["error"]["status"]) == (False, False, "ERROR_MODEL_API_PORT_UNAVAILABLE")
        assert state["port"] == model_api.configured_port() and not model_api_settings.settings_path(guarded).exists()
    # The same request works once the port is free, and the earlier failure is no longer reported.
    assert mucaro.put("/model-api", json={"enabled": True, "port": busy}, headers=AUTH).json()["error"] is None

    monkeypatch.setenv(model_api_settings.RELOAD_ENV, "1")
    state = mucaro.get("/model-api", headers=AUTH).json()
    assert (state["available"], state["unavailable_reason"]) == (False, "ERROR_MODEL_API_NOT_WITH_RELOAD")
    refused = mucaro.put("/model-api", json={"enabled": True, "port": free_port()}, headers=AUTH)
    assert (refused.status_code, refused.json()["detail"]["status"]) == (409, "ERROR_MODEL_API_NOT_WITH_RELOAD")


def test_the_mac_app_store_edition_reports_and_refuses(guarded: Settings) -> None:
    store = replace(guarded, distribution_channel=model_api.MAC_APP_STORE_DISTRIBUTION_CHANNEL)
    state = model_api_settings.describe(store)
    assert (state["available"], state["unavailable_reason"], state["listening"]) == (False, "ERROR_MODEL_API_NOT_PERMITTED", False)
    with pytest.raises(model_api_settings.ModelApiSettingsError) as refused:
        model_api_settings.apply(True, None, store, actor="test")
    assert refused.value.status == "ERROR_MODEL_API_NOT_PERMITTED"
    assert model_api.CONTROL.status()["listening"] is False and not model_api_settings.settings_path(store).exists()


def test_a_key_is_shown_once_listed_without_its_secret_and_revoked_at_once(mucaro: TestClient, guarded: Settings) -> None:
    created = mucaro.post("/model-api/keys", json={"name": "my editor", "scopes": ["inference", "manage"]}, headers=AUTH)
    key = created.json()["key"]
    secret = key.split("-", 2)[2]  # The secret is random and can contain "-" itself.
    assert len(secret) == 43
    assert created.status_code == 200 and key.startswith("mk-") and created.json()["record"]["scopes"] == ["inference", "manage"]
    assert mucaro.post("/model-api/keys", json={"name": "plain"}, headers=AUTH).json()["record"]["scopes"] == ["inference"]

    listing = mucaro.get("/model-api", headers=AUTH)
    assert [(row["name"], row["scopes"]) for row in listing.json()["keys"]] == [("my editor", ["inference", "manage"]), ("plain", ["inference"])]
    assert secret not in listing.text and secret not in model_api_keys.keys_path(guarded).read_text(encoding="utf-8")

    port = mucaro.put("/model-api", json={"enabled": True}, headers=AUTH).json()["port"]
    listener = model_api.CONTROL.start(guarded, port=port)
    assert call(listener, "GET", "/api/tags", key=key)[0] == 200
    key_id = created.json()["record"]["id"]
    assert mucaro.delete(f"/model-api/keys/{key_id}", headers=AUTH).json()["status"] == "MODEL_API_KEY_REVOKED"
    assert call(listener, "GET", "/api/tags", key=key)[0] == 401
    assert [row["name"] for row in mucaro.get("/model-api", headers=AUTH).json()["keys"]] == ["plain"]

    for body, status in (
        ({"name": "plain"}, "ERROR_MODEL_API_KEY_NAME_IN_USE"),
        ({"name": "bad/name"}, "ERROR_MODEL_API_KEY_NAME_INVALID"),
        ({"name": "x", "scopes": ["everything"]}, "ERROR_MODEL_API_KEY_SCOPE_UNKNOWN"),
    ):
        refused = mucaro.post("/model-api/keys", json=body, headers=AUTH)
        assert (refused.status_code, refused.json()["detail"]["status"]) == (400, status)
    missing = mucaro.delete("/model-api/keys/000000000000", headers=AUTH)
    assert (missing.status_code, missing.json()["detail"]["status"]) == (404, "ERROR_MODEL_API_KEY_NOT_FOUND")


def test_the_settings_routes_are_on_mucaro_only_never_on_the_model_api(guarded: Settings) -> None:
    mucaro_routes = {route.path for route in create_app(guarded).routes}
    assert {"/model-api", "/model-api/keys", "/model-api/keys/{key_id}"} <= mucaro_routes
    live = {(method, route.path) for route in model_api.create_model_api(guarded).routes for method in getattr(route, "methods", set()) - {"HEAD"}}
    assert live == set(model_api.ROUTES) and not any(path.startswith("/model-api") for _, path in live)


def test_the_saved_switch_is_read_when_the_service_starts(keep_terminate_handler: None, guarded: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: F811
    import uvicorn

    port = free_port()
    seen: list[bool] = []
    monkeypatch.setattr(uvicorn, "run", lambda *_args, **_kwargs: seen.append(model_api.listener_answers(port)))
    monkeypatch.setattr(cli_module, "shutdown_engines", lambda: None)

    assert cli_main(["serve"], guarded) == 0 and seen == [False]
    model_api_settings.apply(True, port, guarded, actor="test")
    model_api.CONTROL.stop()  # as if Mucaro had been closed

    assert cli_main(["serve"], guarded) == 0 and seen == [False, True]
    assert f"MODEL_API_LISTENING http://127.0.0.1:{port}/v1" in capsys.readouterr().err
    assert not model_api.listener_answers(port)

    # With --reload the saved switch is skipped and the service still starts.
    assert cli_main(["serve", "--reload"], guarded) == 0 and seen == [False, True, False]
    assert os.environ.get(model_api_settings.RELOAD_ENV) == "1"
    monkeypatch.delenv(model_api_settings.RELOAD_ENV)

    # A flag still turns it on when the saved switch is off.
    model_api_settings.apply(False, port, guarded, actor="test")
    assert cli_main(["serve"], guarded) == 0 and seen[-1] is False
    assert cli_main(["serve", "--model-api", "--model-api-port", str(port)], guarded) == 0 and seen[-1] is True

    # The desktop service reads the same switch.
    from backend.app.desktop_shell import LocalService

    model_api_settings.apply(True, port, guarded, actor="test")
    model_api.CONTROL.stop()
    service = LocalService.__new__(LocalService)
    service.settings = guarded
    service.model_api_status = "MODEL_API_OFF"
    service._start_model_api()
    assert service.model_api_status == "MODEL_API_LISTENING" and model_api.listener_answers(port)


def test_a_damaged_settings_file_means_off(guarded: Settings, tmp_path: Path) -> None:
    path = model_api_settings.settings_path(guarded)
    path.parent.mkdir(parents=True, exist_ok=True)
    for text in ("{not json", "[]", json.dumps({"enabled": "yes", "port": "x"}), json.dumps({"enabled": True, "port": 22})):
        path.write_text(text, encoding="utf-8")
        loaded = model_api_settings.load(guarded)
        assert loaded["port"] == model_api.configured_port() and loaded["enabled"] is (text.endswith("22}"))
    path.write_text("{not json", encoding="utf-8")
    assert model_api_settings.start_if_saved(guarded) is None
