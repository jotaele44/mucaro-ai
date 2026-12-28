"""Pause, resume and retry of work runs (Mucarito Agent task controls)."""
from __future__ import annotations

import threading
import time

import pytest
from fastapi.testclient import TestClient

from backend.app import work_runs
from backend.app.conversations import create_conversation
from backend.app.ingestion import ingest_file
from backend.app.main import create_app
from backend.app.tools import TOOL_REGISTRY, ToolDefinition, approve_tool_call, list_tool_calls
from backend.app.work_runs import (
    RunError,
    conversation_activity,
    get_run,
    list_run_events,
    list_runs,
    pause_run,
    reconcile_runs_on_startup,
    resume_run,
    resume_waiting_run,
    retry_run,
    stop_run,
    submit_message,
)
from backend.tests.test_api import make_settings


@pytest.fixture(autouse=True)
def inline_execution():
    work_runs.set_execution_mode("inline")
    yield
    work_runs.set_execution_mode("thread")


@pytest.fixture()
def cfg(tmp_path):
    settings = make_settings(tmp_path)
    settings.ensure_dirs()
    note = tmp_path / "lineage.md"
    note.write_text("Source lineage binds every chunk to a SHA-256 source identity and a stable chunk id.", encoding="utf-8")
    ingest_file(note, settings)
    return settings


@pytest.fixture()
def conversation(cfg):
    return create_conversation("Agent tasks", cfg)["conversation_id"]


def _types(run_id, cfg):
    return [event["type"] for event in list_run_events(run_id, cfg=cfg)]


def _submit(conversation, prompt, cfg, **kwargs):
    return submit_message(conversation, prompt, cfg=cfg, **kwargs)["run"]


def _wait_for(run_id, cfg, state):
    for _ in range(100):
        if get_run(run_id, cfg)["state"] == state:
            return True
        time.sleep(0.05)
    return False


def test_a_waiting_run_pauses_at_once_and_resumes_where_it_was(cfg, conversation):
    run = _submit(conversation, "/status", cfg)
    assert run["state"] == "AWAITING_APPROVAL"
    paused = pause_run(run["run_id"], cfg)
    assert (paused["state"], paused["paused_from"]) == ("PAUSED", "AWAITING_APPROVAL")
    assert paused["run_manifest"]["state"] == "BLOCKED"
    # Pausing decides nothing: the proposed action is still waiting for the person.
    call = list_tool_calls(cfg)["tool_calls"][0]
    assert call["status"] == "PENDING_APPROVAL"
    resumed = resume_run(run["run_id"], cfg)
    assert resumed["state"] == "AWAITING_APPROVAL"
    assert "paused_from" not in resumed
    assert _types(run["run_id"], cfg)[-2:] == ["paused", "resumed"]


def test_an_approval_given_while_paused_takes_effect_only_on_resume(cfg, conversation):
    run = _submit(conversation, "/status", cfg)
    pause_run(run["run_id"], cfg)
    call = list_tool_calls(cfg)["tool_calls"][0]
    approve_tool_call(call["tool_call_id"], cfg=cfg, expected_arguments_sha256=call["arguments_sha256"])
    resume_waiting_run(run["run_id"], cfg)
    assert get_run(run["run_id"], cfg)["state"] == "PAUSED"
    assert list_tool_calls(cfg)["tool_calls"][0]["status"] == "APPROVED"
    assert resume_run(run["run_id"], cfg)["state"] == "COMPLETED"
    assert list_tool_calls(cfg)["tool_calls"][0]["status"] == "EXECUTED"


def test_a_working_run_pauses_after_the_step_in_flight_and_runs_nothing_more(cfg, conversation, monkeypatch):
    work_runs.set_execution_mode("thread")
    started = threading.Event()
    release = threading.Event()

    def slow(arguments, settings):
        started.set()
        release.wait(5)
        return {"status": "SLOW_OK"}

    monkeypatch.setitem(TOOL_REGISTRY, "test.slow", ToolDefinition("test.slow", "slow", False, True, slow))
    monkeypatch.setitem(work_runs.COMMANDS, "/slow", {"tool": "test.slow", "usage": "/slow", "arg": None})
    run = _submit(conversation, "/slow\n/status\nHow does source lineage work?", cfg, mode="auto")
    assert started.wait(5)
    requested = pause_run(run["run_id"], cfg)
    assert requested["state"] == "RUNNING" and requested["pause_requested"] is True
    release.set()
    assert _wait_for(run["run_id"], cfg, "PAUSED")
    calls = {call["tool_name"]: call["status"] for call in list_tool_calls(cfg)["tool_calls"]}
    assert calls["test.slow"] == "EXECUTED"  # the action in flight was allowed to finish
    assert calls["source_library.status"] != "EXECUTED"
    assert "text_delta" not in _types(run["run_id"], cfg)
    resume_run(run["run_id"], cfg)
    assert _wait_for(run["run_id"], cfg, "COMPLETED")
    calls = {call["tool_name"]: call["status"] for call in list_tool_calls(cfg)["tool_calls"]}
    assert calls["source_library.status"] == "EXECUTED"


def test_a_pause_not_yet_carried_out_can_be_withdrawn(cfg, conversation, monkeypatch):
    work_runs.set_execution_mode("thread")
    started = threading.Event()
    release = threading.Event()

    def slow(arguments, settings):
        started.set()
        release.wait(5)
        return {"status": "SLOW_OK"}

    monkeypatch.setitem(TOOL_REGISTRY, "test.slow", ToolDefinition("test.slow", "slow", False, True, slow))
    monkeypatch.setitem(work_runs.COMMANDS, "/slow", {"tool": "test.slow", "usage": "/slow", "arg": None})
    run = _submit(conversation, "/slow", cfg, mode="auto")
    assert started.wait(5)
    pause_run(run["run_id"], cfg)
    assert resume_run(run["run_id"], cfg).get("pause_requested") is False
    release.set()
    assert _wait_for(run["run_id"], cfg, "COMPLETED")
    assert "paused" not in _types(run["run_id"], cfg)


def test_a_paused_run_keeps_its_chat_occupied_and_later_messages_queue_behind_it(cfg, conversation):
    run = _submit(conversation, "/status", cfg)
    pause_run(run["run_id"], cfg)
    later = _submit(conversation, "How does source lineage work?", cfg)
    assert later["state"] == "QUEUED"
    assert conversation_activity(cfg)[conversation]["state"] == "PAUSED"
    assert conversation_activity(cfg)[conversation]["queued"] == 1
    with pytest.raises(RunError) as refused:
        submit_message(conversation, "scheduled prompt", require_idle=True, cfg=cfg)
    assert refused.value.status == "ERROR_RUN_CONFLICTING_ACTIVE"


def test_stop_ends_a_paused_run_and_releases_the_queue(cfg, conversation):
    run = _submit(conversation, "/status", cfg)
    later = _submit(conversation, "How does source lineage work?", cfg)
    pause_run(run["run_id"], cfg)
    stopped = stop_run(run["run_id"], cfg=cfg)
    assert stopped["state"] == "INTERRUPTED"
    assert list_tool_calls(cfg)["tool_calls"][0]["status"] == "CANCELLED"
    assert get_run(later["run_id"], cfg)["state"] == "COMPLETED"


def test_a_paused_run_survives_a_restart_and_resumes_afterwards(cfg, conversation):
    run = _submit(conversation, "/status", cfg)
    pause_run(run["run_id"], cfg)
    assert reconcile_runs_on_startup(cfg)["interrupted"] == []
    assert get_run(run["run_id"], cfg)["state"] == "PAUSED"
    assert resume_run(run["run_id"], cfg)["state"] == "AWAITING_APPROVAL"
    approve_tool_call(get_run(run["run_id"], cfg)["tool_call_ids"][0], cfg=cfg)
    resume_waiting_run(run["run_id"], cfg)
    assert get_run(run["run_id"], cfg)["state"] == "COMPLETED"


@pytest.mark.parametrize(
    ("action", "status"),
    [(pause_run, "ERROR_RUN_ALREADY_FINISHED"), (resume_run, "ERROR_RUN_NOT_PAUSED"), (retry_run, "ERROR_RUN_NOT_RETRYABLE")],
)
def test_controls_refuse_a_run_they_do_not_apply_to(cfg, conversation, action, status):
    done = _submit(conversation, "How does source lineage work?", cfg)
    assert done["state"] == "COMPLETED"
    with pytest.raises(RunError) as refused:
        action(done["run_id"], cfg)
    assert refused.value.status == status


def test_a_queued_message_cannot_be_paused(cfg, conversation):
    _submit(conversation, "/status", cfg)
    queued = _submit(conversation, "How does source lineage work?", cfg)
    with pytest.raises(RunError) as refused:
        pause_run(queued["run_id"], cfg)
    assert refused.value.status == "ERROR_RUN_NOT_STARTED"


def test_retry_starts_a_new_run_that_needs_a_fresh_approval(cfg, conversation):
    first = _submit(conversation, "/status", cfg)
    stop_run(first["run_id"], cfg=cfg)
    result = retry_run(first["run_id"], cfg)
    retry = result["run"]
    assert result["status"] == "RUN_SUBMITTED"
    assert retry["run_id"] != first["run_id"]
    assert (retry["retry_of"], retry["prompt"], retry["mode"]) == (first["run_id"], "/status", "ask")
    assert get_run(retry["run_id"], cfg)["state"] == "AWAITING_APPROVAL"
    statuses = sorted(call["status"] for call in list_tool_calls(cfg)["tool_calls"])
    assert statuses == ["CANCELLED", "PENDING_APPROVAL"]  # the earlier decision is not reused
    again = retry_run(first["run_id"], cfg)
    assert (again["status"], again["run"]["run_id"]) == ("RUN_DUPLICATE_RETURNED", retry["run_id"])


def test_api_pause_resume_retry_and_the_state_filter(cfg, conversation):
    client = TestClient(create_app(cfg))
    run_id = client.post(f"/conversations/{conversation}/messages", json={"prompt": "/status"}).json()["run"]["run_id"]
    paused = client.post(f"/work-runs/{run_id}/pause")
    assert (paused.status_code, paused.json()["status"], paused.json()["run"]["state"]) == (200, "RUN_PAUSED", "PAUSED")
    listed = client.get("/work-runs", params={"state": "PAUSED"}).json()["runs"]
    assert [(row["run_id"], row["paused_from"]) for row in listed] == [(run_id, "AWAITING_APPROVAL")]
    assert client.get("/work-runs", params={"state": "RUNNING,QUEUED"}).json()["runs"] == []
    resumed = client.post(f"/work-runs/{run_id}/resume")
    assert (resumed.status_code, resumed.json()["run"]["state"]) == (200, "AWAITING_APPROVAL")
    assert client.post(f"/work-runs/{run_id}/resume").status_code == 409
    assert client.post(f"/work-runs/{run_id}/retry").status_code == 409
    assert client.post("/work-runs/wrun_missing/pause").status_code == 404
    client.post(f"/work-runs/{run_id}/stop")
    retried = client.post(f"/work-runs/{run_id}/retry")
    assert (retried.status_code, retried.json()["status"], retried.json()["retry_of"]) == (200, "RUN_RETRY_SUBMITTED", run_id)
    assert client.post(f"/work-runs/{run_id}/retry").json()["status"] == "RUN_RETRY_ALREADY_SUBMITTED"
    assert list_runs(cfg=cfg)["runs"][0]["retry_of"] == run_id


def test_api_run_controls_require_the_operator_token(tmp_path):
    settings = make_settings(tmp_path, operator_token="t" * 40)
    client = TestClient(create_app(settings))
    for action in ("pause", "resume", "retry"):
        assert client.post(f"/work-runs/wrun_x/{action}").status_code == 401
