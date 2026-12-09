"""Built-in model engine (SD-014): supervisor, scheduler and the `builtin_engine` provider.

No real `llama-server` and no real model run here. The engine executable is `fake_llama_server.py`, started as a
real separate process through the same resolver, arguments and key file as the real one; the model files are the
few-hundred-byte generated GGUF headers from the model store tests. What these tests establish is how Mucaro
starts, addresses, shares, stops and recovers an engine process, not what a model answers.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app import model_engine, model_router, model_scheduler
from backend.app.cli import main as cli_main
from backend.app.config import Settings
from backend.app.contracts import validate_contract
from backend.app.ingestion import ingest_file
from backend.app.main import create_app
from backend.app.model_engine import EngineError, list_registered, reap_registered, registry_path
from backend.app.model_router import ModelProviderError, generate_answer, generate_turn, model_provider_status
from backend.app.model_scheduler import SCHEDULER
from backend.app.model_store import import_model
from backend.app.offline import build_offline_manifest
from backend.app.permissions import grant_directory
from backend.app.services import answer_question
from backend.tests.test_model_store import make_settings, text_model

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the fake engine is a POSIX shell wrapper")

FAKE = Path(__file__).with_name("fake_llama_server.py")
CHUNK = [{"chunk_id": "chunk_abc123", "source_id": "src_abc", "text": "Lineage binds chunks to sources."}]
PROVIDER = "builtin_engine"


@pytest.fixture()
def record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Install the fake engine as the bundled `llama-server` and return the folder it writes its records to."""
    tools = tmp_path / "runtime-bin"
    tools.mkdir()
    wrapper = tools / "llama-server"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE}" "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    folder = tmp_path / "engine-record"
    monkeypatch.setenv("MUCARO_AI_BUNDLED_TOOLS_DIR", str(tools))
    monkeypatch.setenv("MUCARO_AI_BUNDLED_TOOLS_ONLY", "1")
    monkeypatch.setenv("FAKE_ENGINE_RECORD", str(folder))
    monkeypatch.setenv("MUCARO_AI_ENGINE_START_TIMEOUT", "20")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.invalid:9")  # loopback traffic must bypass any proxy
    for name in ("FAKE_ENGINE_MODE", "MUCARO_AI_ENGINE_MODEL", "MUCARO_AI_ENGINE_KEEP_ALIVE", "MUCARO_AI_ENGINE_MAX_LOADED",
                 "MUCARO_AI_ENGINE_MEMORY_BYTES", "MUCARO_AI_ENGINE_CONTEXT"):
        monkeypatch.delenv(name, raising=False)
    SCHEDULER.reopen()
    yield folder
    SCHEDULER.shutdown()
    SCHEDULER.reopen()


@pytest.fixture()
def cfg(tmp_path: Path, record: Path) -> Settings:
    settings = make_settings(tmp_path / "project")
    settings.ensure_dirs()
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    grant_directory(downloads, settings, granted_by="test")
    for name, marker in (("tiny", "a"), ("other", "b")):
        path = downloads / f"{name}.gguf"
        path.write_bytes(text_model(marker))
        import_model(str(path), name, settings)
    return settings


def starts(record: Path) -> list[dict]:
    return [json.loads(path.read_text(encoding="utf-8")) for path in sorted(record.glob("start-*.json"))]


def requests_seen(record: Path) -> list[dict]:
    path = record / "requests.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def option(argv: list[str], name: str) -> str:
    return argv[argv.index(name) + 1]


def wait_gone(pid: int, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not model_engine._pid_alive(pid):
            return True
        time.sleep(0.05)
    return False


# --- provider status ----------------------------------------------------------------------------------------------


def test_provider_is_ready_with_an_engine_and_a_model_and_starts_nothing(cfg: Settings, record: Path) -> None:
    status = model_provider_status(PROVIDER, cfg)

    assert status["status"] == "MODEL_PROVIDER_READY"
    assert status["locality"] == "local"
    assert status["local_server"]["installed_models"] == ["other:latest", "tiny:latest"]
    assert status["local_server"]["engine"]["bundled"] is True
    assert status["resolved_model"] == "other:latest"
    assert "ENGINE_MODEL_AUTO_SELECTED:other:latest" in status["warnings"]
    assert model_router.supports_tool_calls(PROVIDER)
    assert starts(record) == []


def test_provider_names_a_missing_model_and_a_missing_engine(cfg: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    missing = model_provider_status(PROVIDER, cfg, "absent")
    assert missing["status"] == "MODEL_PROVIDER_NOT_READY"
    assert "ENGINE_MODEL_NOT_INSTALLED:absent:latest" in missing["warnings"]
    assert model_provider_status(PROVIDER, cfg, "Tiny")["resolved_model"] == "tiny:latest"

    empty = tmp_path / "no-tools"
    empty.mkdir()
    monkeypatch.setenv("MUCARO_AI_BUNDLED_TOOLS_DIR", str(empty))
    absent = model_provider_status(PROVIDER, cfg)
    assert absent["status"] == "MODEL_PROVIDER_NOT_READY"
    assert absent["warnings"] == ["ENGINE_BINARY_NOT_FOUND"]
    with pytest.raises(ModelProviderError) as exc:
        generate_answer("q", CHUNK, model_provider=PROVIDER, cfg=cfg)
    assert exc.value.status == "ERROR_ENGINE_BINARY_NOT_FOUND"


def test_empty_store_is_reported_and_refused(tmp_path: Path, record: Path) -> None:
    settings = make_settings(tmp_path / "empty-project")
    settings.ensure_dirs()
    status = model_provider_status(PROVIDER, settings)
    assert status["status"] == "MODEL_PROVIDER_NOT_READY"
    assert status["warnings"] == ["ENGINE_STORE_HAS_NO_MODELS"]
    with pytest.raises(ModelProviderError) as exc:
        generate_answer("q", CHUNK, model_provider=PROVIDER, cfg=settings)
    assert exc.value.status == "ERROR_ENGINE_MODEL_NOT_INSTALLED"
    assert starts(record) == []


def test_mac_app_store_channel_never_starts_an_engine(cfg: Settings, record: Path) -> None:
    store_cfg = replace(cfg, distribution_channel="mac_app_store")

    status = model_provider_status(PROVIDER, store_cfg)
    assert status["status"] == "MODEL_PROVIDER_NOT_READY"
    assert status["warnings"] == ["ENGINE_NOT_PERMITTED:ERROR_PERMISSION_DENIED"]
    with pytest.raises(ModelProviderError) as exc:
        generate_answer("q", CHUNK, model_provider=PROVIDER, model_name="tiny", cfg=store_cfg)
    assert exc.value.status == "ERROR_PERMISSION_DENIED"
    assert starts(record) == []


# --- answering ----------------------------------------------------------------------------------------------------


def test_cited_answer_and_the_way_the_engine_was_started(cfg: Settings, record: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLAMA_API_KEY", "parent-key")
    monkeypatch.setenv("LLAMA_ARG_HOST", "0.0.0.0")

    result = generate_answer("How does lineage work?", CHUNK, model_provider=PROVIDER, model_name="tiny", cfg=cfg)

    assert result["model_provider"] == PROVIDER
    assert result["model_name"] == "tiny:latest"
    assert result["cited_chunk_ids"] == ["chunk_abc123"]
    assert result["model_usage"]["total_tokens"]["value"] == 16
    assert result["streamed"] is False

    (start,) = starts(record)
    argv = start["argv"]
    assert option(argv, "--host") == "127.0.0.1"
    assert option(argv, "--alias") == "tiny:latest"
    assert option(argv, "--ctx-size") == "4096"  # the model's own limit is below the 8192 ceiling
    assert "--no-ui" in argv and "--embeddings" not in argv
    assert start["model_exists"] is True
    assert Path(option(argv, "--model")).parent.name == "blobs"
    assert start["key_file_mode"] == "0o600"
    assert start["llama_env"] == []  # nothing from the parent can add a key or move the listener

    (loaded,) = SCHEDULER.ps(cfg)["loaded"]
    assert loaded["model"] == "tiny:latest" and loaded["in_use"] == 0 and loaded["alive"] is True
    (row,) = list_registered(cfg)
    assert row["pid"] == start["pid"] and row["owned_by_this_process"] is True
    assert "key_file" not in row


def test_streamed_answer_arrives_in_pieces(cfg: Settings) -> None:
    pieces: list[str] = []
    result = generate_answer("q", CHUNK, model_provider=PROVIDER, model_name="tiny", cfg=cfg, on_text_delta=pieces.append)
    assert len(pieces) > 1
    assert "".join(pieces).strip() == result["answer"]
    assert result["streamed"] is True
    assert result["model_usage"]["input_tokens"]["value"] == 11


def test_a_file_attached_to_the_message_reaches_the_engine(cfg: Settings, record: Path) -> None:
    attachments = {"blocks": [{"kind": "text", "name": "notes.txt", "text": "the owl flies at dusk"}], "earlier": []}

    result = generate_answer("What do my notes say?", CHUNK, model_provider=PROVIDER, model_name="tiny", cfg=cfg, attachments=attachments)

    assert result["model_provider"] == PROVIDER
    (seen,) = requests_seen(record)
    user = seen["payload"]["messages"][-1]
    assert user["role"] == "user"
    assert "the owl flies at dusk" in user["content"] and 'name="notes.txt"' in user["content"]


def test_tool_turn_goes_through_the_engine(cfg: Settings) -> None:
    tools = [{"name": "web.search", "description": "Search the web.", "parameters": {"type": "object", "properties": {}}}]
    turn = generate_turn([{"role": "user", "content": "find it"}], tools, model_provider=PROVIDER, model_name="tiny", cfg=cfg)
    assert turn["model_provider"] == PROVIDER
    assert turn["tool_protocol"] == "native"
    assert turn["tool_calls"] == [{"id": "call_1", "name": "web.search", "arguments": {}}]


def test_the_engine_refuses_a_request_without_its_key(cfg: Settings) -> None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with model_scheduler.lease("tiny", cfg) as instance:
        assert instance.base_url.startswith("http://127.0.0.1:")
        with pytest.raises(urllib.error.HTTPError) as exc:
            opener.open(f"{instance.base_url}/models", timeout=5)
        assert exc.value.code == 401
        request = urllib.request.Request(f"{instance.base_url}/models", headers={"Authorization": f"Bearer {instance.api_key}"})
        with opener.open(request, timeout=5) as response:
            assert response.status == 200


def test_answer_pipeline_produces_a_valid_trace(cfg: Settings, tmp_path: Path) -> None:
    note = tmp_path / "project" / "lineage.md"
    note.write_text("Source lineage binds every chunk to a SHA-256 source identity.", encoding="utf-8")
    ingest_file(note, cfg)
    trace = answer_question("How does source lineage work?", model_provider=PROVIDER, model_name="tiny", cfg=cfg)
    assert trace["model_provider"] == PROVIDER
    assert trace["citation_status"] == "CITATION_OK"
    validate_contract("answer_trace", trace)


# --- scheduling ---------------------------------------------------------------------------------------------------


def test_a_loaded_model_is_reused_then_unloaded_when_its_keep_alive_ends(cfg: Settings, record: Path) -> None:
    generate_answer("one", CHUNK, model_provider=PROVIDER, model_name="tiny", cfg=cfg)
    generate_answer("two", CHUNK, model_provider=PROVIDER, model_name="tiny", cfg=cfg)
    assert len(starts(record)) == 1
    assert len(requests_seen(record)) == 2
    (loaded,) = SCHEDULER.ps(cfg)["loaded"]
    assert 0 < loaded["unloads_in_seconds"] <= 300

    for entry in SCHEDULER._loaded.values():
        entry.expires_at = time.monotonic() - 1
    assert SCHEDULER.expire() == 1
    assert SCHEDULER.ps(cfg)["loaded"] == []
    assert wait_gone(loaded["pid"])
    assert list_registered(cfg) == []
    assert list((cfg.processed_dir / "engine" / "keys").iterdir()) == []


def test_keep_alive_zero_unloads_after_each_request(cfg: Settings, record: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MUCARO_AI_ENGINE_KEEP_ALIVE", "0")
    generate_answer("one", CHUNK, model_provider=PROVIDER, model_name="tiny", cfg=cfg)
    assert SCHEDULER.ps(cfg)["loaded"] == []
    assert wait_gone(starts(record)[0]["pid"])


def test_loading_a_second_model_unloads_the_idle_one(cfg: Settings, record: Path) -> None:
    generate_answer("one", CHUNK, model_provider=PROVIDER, model_name="tiny", cfg=cfg)
    first = starts(record)[0]["pid"]
    generate_answer("two", CHUNK, model_provider=PROVIDER, model_name="other", cfg=cfg)

    assert [row["model"] for row in SCHEDULER.ps(cfg)["loaded"]] == ["other:latest"]
    assert wait_gone(first)


def test_a_model_in_use_is_never_unloaded_to_make_room(cfg: Settings, record: Path) -> None:
    with model_scheduler.lease("tiny", cfg) as held:
        with pytest.raises(ModelProviderError) as exc:
            generate_answer("two", CHUNK, model_provider=PROVIDER, model_name="other", cfg=cfg)
        assert exc.value.status == "ERROR_ENGINE_BUSY"
        with pytest.raises(EngineError) as busy:
            SCHEDULER.unload("tiny", cfg)
        assert busy.value.status == "ERROR_ENGINE_BUSY"
        assert held.alive()
    assert len(starts(record)) == 1


def test_two_models_stay_loaded_when_the_limit_allows(cfg: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MUCARO_AI_ENGINE_MAX_LOADED", "2")
    SCHEDULER.load("tiny", cfg)
    SCHEDULER.load("other", cfg)
    assert sorted(row["model"] for row in SCHEDULER.ps(cfg)["loaded"]) == ["other:latest", "tiny:latest"]
    assert SCHEDULER.unload(None, cfg)["unloaded"] and SCHEDULER.ps(cfg)["loaded"] == []


def test_a_model_larger_than_the_memory_budget_is_refused_before_any_start(cfg: Settings, record: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MUCARO_AI_ENGINE_MEMORY_BYTES", str(64 * 1024 * 1024))
    with pytest.raises(ModelProviderError) as exc:
        generate_answer("q", CHUNK, model_provider=PROVIDER, model_name="tiny", cfg=cfg)
    assert exc.value.status == "ERROR_ENGINE_MODEL_TOO_LARGE"
    assert starts(record) == []


# --- failure and recovery -----------------------------------------------------------------------------------------


def test_an_engine_that_dies_once_is_started_again_and_the_answer_arrives(cfg: Settings, record: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_ENGINE_MODE", "crash_on_chat_once")
    result = generate_answer("q", CHUNK, model_provider=PROVIDER, model_name="tiny", cfg=cfg)
    assert result["cited_chunk_ids"] == ["chunk_abc123"]
    assert len(starts(record)) == 2
    assert len(list_registered(cfg)) == 1


def test_an_engine_that_keeps_dying_is_reported_after_one_restart(cfg: Settings, record: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_ENGINE_MODE", "crash_on_chat")
    with pytest.raises(ModelProviderError) as exc:
        generate_answer("q", CHUNK, model_provider=PROVIDER, model_name="tiny", cfg=cfg)
    assert exc.value.status == "ERROR_ENGINE_CRASHED"
    assert len(starts(record)) == 2
    assert SCHEDULER.ps(cfg)["loaded"] == []
    assert list_registered(cfg) == []


def test_an_engine_that_exits_while_loading_reports_its_last_output(cfg: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_ENGINE_MODE", "exit_on_start")
    with pytest.raises(ModelProviderError) as exc:
        generate_answer("q", CHUNK, model_provider=PROVIDER, model_name="tiny", cfg=cfg)
    assert exc.value.status == "ERROR_ENGINE_START_FAILED"
    assert "failed to load model" in exc.value.detail
    assert list_registered(cfg) == []


def test_an_engine_that_never_becomes_ready_is_stopped(cfg: Settings, record: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_ENGINE_MODE", "never_ready")
    monkeypatch.setenv("MUCARO_AI_ENGINE_START_TIMEOUT", "1")
    with pytest.raises(ModelProviderError) as exc:
        generate_answer("q", CHUNK, model_provider=PROVIDER, model_name="tiny", cfg=cfg)
    assert exc.value.status == "ERROR_ENGINE_START_TIMEOUT"
    (start,) = starts(record)
    assert wait_gone(start["pid"])
    assert list_registered(cfg) == []


def test_shutdown_stops_engines_even_while_in_use(cfg: Settings) -> None:
    with model_scheduler.lease("tiny", cfg) as instance:
        pid = instance.pid
        assert model_scheduler.shutdown_all() == 1
        assert wait_gone(pid)
        with pytest.raises(EngineError) as exc:
            SCHEDULER.load("other", cfg)
        assert exc.value.status == "ERROR_ENGINE_SHUTTING_DOWN"
    assert list_registered(cfg) == []


# --- engines left behind by another process -----------------------------------------------------------------------


def _dead_pid() -> int:
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


def _orphan(cfg: Settings, tmp_path: Path, record: Path) -> tuple[subprocess.Popen, Path]:
    """An engine process no scheduler owns, as a killed Mucaro would leave it."""
    key_file = tmp_path / "orphan.key"
    key_file.write_text("orphan-key\n", encoding="utf-8")
    model = tmp_path / "orphan.gguf"
    model.write_bytes(text_model("o"))
    port = model_engine._free_loopback_port()
    command = model_engine.build_command(
        str(Path(os.environ["MUCARO_AI_BUNDLED_TOOLS_DIR"]) / "llama-server"), model,
        port=port, key_file=key_file, alias="orphan", context_tokens=None, role="text",
    )
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 20
    while not model_engine._health(port) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert model_engine._health(port)
    return process, key_file


def _row(instance_id: str, pid: int, supervisor: int, key_file: Path) -> dict:
    return {"instance_id": instance_id, "pid": pid, "supervisor_pid": supervisor, "port": 1, "ref": "orphan:latest",
            "digest": "sha256:" + "0" * 64, "role": "text", "binary": "llama-server", "key_file": str(key_file),
            "size_bytes": 1, "started_at": "2026-01-01T00:00:00Z"}


def test_start_stops_engines_whose_mucaro_is_gone_and_only_those(cfg: Settings, tmp_path: Path, record: Path) -> None:
    orphan, key_file = _orphan(cfg, tmp_path, record)
    bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        rows = [
            _row("orphan", orphan.pid, _dead_pid(), key_file),
            # A recycled process id: alive, but its command line does not carry this row's key file.
            _row("recycled", bystander.pid, _dead_pid(), tmp_path / "never-used.key"),
            # An engine whose Mucaro is still running is not this process's to stop.
            _row("foreign", bystander.pid, bystander.pid, tmp_path / "foreign.key"),
        ]
        registry_path(cfg).write_text(json.dumps({"instances": rows}), encoding="utf-8")

        create_app(cfg)  # starting the app is what runs the cleanup

        orphan.wait(10)
        assert bystander.poll() is None
        assert not key_file.exists()
        assert [row["instance_id"] for row in list_registered(cfg)] == ["foreign"]

        stopped = reap_registered(cfg, include_live_supervisors=True)
        assert stopped["cleared"] == ["foreign"] and stopped["stopped"] == []
        assert bystander.poll() is None  # still not signalled: it is not an engine
    finally:
        for process in (orphan, bystander):
            if process.poll() is None:
                process.kill()
            process.wait()


def test_engine_stop_command_stops_an_engine_of_a_running_mucaro(cfg: Settings, tmp_path: Path, record: Path, capsys: pytest.CaptureFixture[str]) -> None:
    orphan, key_file = _orphan(cfg, tmp_path, record)
    owner = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        registry_path(cfg).write_text(json.dumps({"instances": [_row("theirs", orphan.pid, owner.pid, key_file)]}), encoding="utf-8")

        assert cli_main(["engine", "ps"], cfg) == 0
        listed = json.loads(capsys.readouterr().out)
        assert listed["instances"][0]["alive"] is True and listed["instances"][0]["supervisor_alive"] is True
        assert "key_file" not in listed["instances"][0]

        assert cli_main(["engine", "stop"], cfg) == 0
        assert json.loads(capsys.readouterr().out) == {"status": "ENGINE_STOPPED", "stopped": ["theirs"], "cleared": [], "kept": []}
        orphan.wait(10)
        assert owner.poll() is None
    finally:
        for process in (orphan, owner):
            if process.poll() is None:
                process.kill()
            process.wait()


# --- API, CLI and manifests ---------------------------------------------------------------------------------------


def test_engine_routes_load_list_and_unload(cfg: Settings) -> None:
    client = TestClient(create_app(cfg))

    idle = client.get("/engine/ps").json()
    assert idle["loaded"] == [] and idle["engine"]["available"] is True

    loaded = client.post("/engine/load", json={"model": "tiny"})
    assert loaded.status_code == 200
    assert [row["model"] for row in loaded.json()["loaded"]] == ["tiny:latest"]
    assert client.get("/models").status_code == 200

    assert client.post("/engine/load", json={"model": "absent"}).status_code == 404
    assert client.post("/engine/unload", json={"model": "other"}).status_code == 404
    assert client.post("/engine/unload", json={"model": "tiny"}).json()["unloaded"] == ["tiny:latest"]
    assert client.get("/engine/ps").json()["loaded"] == []


def test_engine_run_command_answers_without_sources(cfg: Settings, record: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli_main(["engine", "run", "tiny", "Say hello", "--format", "text"], cfg) == 0
    assert capsys.readouterr().out.strip() == "Engine answer from tiny:latest (chunk_id=none)."

    assert cli_main(["engine", "run", "absent", "Say hello"], cfg) == 2
    assert "ERROR_ENGINE_MODEL_NOT_INSTALLED" in capsys.readouterr().err


def test_offline_manifest_counts_the_engine_as_a_local_capability(cfg: Settings) -> None:
    rows = {row["capability"]: row for row in build_offline_manifest(cfg=cfg)["capabilities"]}
    assert rows["model:builtin_engine"]["state_now"] == "AVAILABLE_LOCALLY"
    assert rows["model:builtin_engine"]["provider_status"] == "MODEL_PROVIDER_READY"
