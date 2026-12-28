"""The Mucarito Agent read model: what is running, what waits on the person, and what became of each approval."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from backend.app import work_runs
from backend.app.agent_overview import agent_approvals, agent_overview
from backend.app.conversations import create_conversation
from backend.app.main import create_app
from backend.app.schedules import create_schedule
from backend.app.tools import approve_tool_call, deny_tool_call, list_tool_calls
from backend.app.work_runs import get_run, pause_run, resume_waiting_run, submit_message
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
    return settings


def _pending(cfg):
    return next(call for call in list_tool_calls(cfg)["tool_calls"] if call["status"] == "PENDING_APPROVAL")


def test_an_idle_agent_reports_nothing_to_do(cfg):
    overview = agent_overview(cfg)
    assert overview["agent_state"] == "IDLE"
    assert set(overview["counts"].values()) == {0}
    assert (overview["active"], overview["recent"], overview["upcoming"], overview["attention_total"]) == ([], [], [], 0)
    assert overview["scheduler_running"] is False
    approvals = agent_approvals(cfg)
    assert [approvals[key] for key in ("proposed", "authorized", "executed", "verified", "closed", "questions", "entries")] == [[]] * 7


def test_a_proposed_action_needs_the_person_and_is_never_granted_by_reading(cfg):
    chat = create_conversation("Status check", cfg)["conversation_id"]
    run = submit_message(chat, "/status", cfg=cfg)["run"]
    overview = agent_overview(cfg)
    assert overview["agent_state"] == "NEEDS_YOU"
    assert overview["attention"]["approvals"] == 1 and overview["attention_total"] == 1
    assert [(row["run_id"], row["conversation_title"]) for row in overview["active"]] == [(run["run_id"], "Status check")]
    approvals = agent_approvals(cfg)
    proposed = approvals["proposed"]
    assert len(proposed) == 1
    assert proposed[0]["conversation_id"] == chat and proposed[0]["conversation_title"] == "Status check"
    assert proposed[0]["arguments_sha256"] == _pending(cfg)["arguments_sha256"]
    assert proposed[0]["verified"] is False
    # Reading the queue twice decides nothing.
    agent_approvals(cfg)
    assert _pending(cfg)["status"] == "PENDING_APPROVAL"
    assert get_run(run["run_id"], cfg)["state"] == "AWAITING_APPROVAL"


def test_an_approval_moves_from_proposed_to_authorized_to_verified(cfg):
    chat = create_conversation("Lifecycle", cfg)["conversation_id"]
    run = submit_message(chat, "/status", cfg=cfg)["run"]
    pause_run(run["run_id"], cfg)  # hold the run so the authorized step can be observed
    call = _pending(cfg)
    approve_tool_call(call["tool_call_id"], cfg=cfg, expected_arguments_sha256=call["arguments_sha256"])
    approvals = agent_approvals(cfg)
    assert [row["tool_call_id"] for row in approvals["authorized"]] == [call["tool_call_id"]]
    assert approvals["proposed"] == [] and approvals["verified"] == []
    assert agent_overview(cfg)["agent_state"] == "PAUSED"

    work_runs.resume_run(run["run_id"], cfg)
    assert get_run(run["run_id"], cfg)["state"] == "COMPLETED"
    approvals = agent_approvals(cfg)
    assert approvals["audit_chain"]["status"] == "TOOL_AUDIT_CHAIN_OK"
    assert [(row["tool_call_id"], row["verified"]) for row in approvals["verified"]] == [(call["tool_call_id"], True)]
    assert approvals["authorized"] == [] and approvals["executed"] == []
    overview = agent_overview(cfg)
    assert overview["agent_state"] == "IDLE" and overview["counts"]["COMPLETED"] == 1
    assert [row["run_id"] for row in overview["recent"]] == [run["run_id"]]


def test_an_executed_action_is_not_called_verified_when_the_audit_chain_is_broken(cfg, monkeypatch):
    chat = create_conversation("Tampered", cfg)["conversation_id"]
    run = submit_message(chat, "/status", cfg=cfg)["run"]
    call = _pending(cfg)
    approve_tool_call(call["tool_call_id"], cfg=cfg, expected_arguments_sha256=call["arguments_sha256"])
    resume_waiting_run(run["run_id"], cfg)
    assert agent_approvals(cfg)["verified"]
    monkeypatch.setattr("backend.app.agent_overview.verify_tool_audit_chain", lambda cfg: {"status": "TOOL_AUDIT_CHAIN_BROKEN"})
    approvals = agent_approvals(cfg)
    assert approvals["verified"] == []
    assert [(row["tool_call_id"], row["verified"]) for row in approvals["executed"]] == [(call["tool_call_id"], False)]


def test_a_declined_action_is_closed_and_asks_for_nothing_more(cfg):
    chat = create_conversation("Declined", cfg)["conversation_id"]
    submit_message(chat, "/status", cfg=cfg)
    call = _pending(cfg)
    deny_tool_call(call["tool_call_id"], cfg=cfg)
    approvals = agent_approvals(cfg)
    assert [row["status"] for row in approvals["closed"]] == ["DENIED"]
    assert approvals["proposed"] == []
    assert agent_overview(cfg)["attention"]["approvals"] == 0


def test_upcoming_schedules_are_listed_by_next_run(cfg):
    schedule = create_schedule(title="Morning brief", prompt="Summarise new sources.", mode="ask", cadence={"kind": "daily", "time": "08:00"}, cfg=cfg)
    overview = agent_overview(cfg)
    assert overview["schedule_count"] == 1
    assert [(row["title"], row["conversation_id"]) for row in overview["upcoming"]] == [("Morning brief", schedule["conversation_id"])]
    assert overview["upcoming"][0]["next_run_at"]


def test_agent_routes_return_the_read_model(cfg):
    client = TestClient(create_app(cfg))
    chat = create_conversation("Routed", cfg)["conversation_id"]
    submit_message(chat, "/status", cfg=cfg)
    overview = client.get("/agent/overview").json()
    assert (overview["status"], overview["agent_state"]) == ("AGENT_OVERVIEW_OK", "NEEDS_YOU")
    approvals = client.get("/agent/approvals").json()
    assert approvals["status"] == "AGENT_APPROVALS_OK" and len(approvals["proposed"]) == 1
    # The read model exposes no way to decide: only GET is routed.
    assert client.post("/agent/approvals", json={}).status_code == 405
