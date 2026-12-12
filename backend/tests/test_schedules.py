"""Scheduled tasks: a prompt Mucaro sends to its own chat on a plain cadence, never approving anything itself."""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from backend.app import schedules, work_runs
from backend.app.conversations import delete_conversation, get_conversation
from backend.app.error_categories import classify_error
from backend.app.governance_audit import load_governance_events
from backend.app.main import create_app
from backend.app.schedules import (
    ScheduleError,
    create_schedule,
    delete_schedule,
    list_schedules,
    next_run_after,
    normalize_cadence,
    run_now,
    tick,
    update_schedule,
)
from backend.app.work_runs import RunError, get_run, list_runs
from backend.tests.test_agent_loop import AGENT, _call, _Scripted, _text, server  # noqa: F401 - server is a fixture
from backend.tests.test_api import make_settings

SECRET_WORDS = "summarise the overnight build log for Dana"


@pytest.fixture()
def cfg(tmp_path):
    settings = make_settings(tmp_path)
    settings.ensure_dirs()
    return settings


@pytest.fixture()
def utc_clock(monkeypatch):
    """Pin this computer's local time zone to UTC so daily and weekly times are easy to read."""
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.fixture()
def inline_runs():
    work_runs.set_execution_mode("inline")
    yield
    work_runs.set_execution_mode("thread")


def _due(schedule_id, cfg):
    row = next(row for row in list_schedules(cfg) if row["schedule_id"] == schedule_id)
    return datetime.fromisoformat(row["next_run_at"].replace("Z", "+00:00"))


def _make(cfg, **overrides):
    spec = {"title": "Nightly build", "prompt": SECRET_WORDS, "mode": "ask", "cadence": {"kind": "interval", "minutes": 60}}
    spec.update(overrides)
    return create_schedule(cfg=cfg, **spec)


def test_cadences_are_plain_and_validated():
    assert normalize_cadence({"kind": "interval", "minutes": "30"}) == {"kind": "interval", "minutes": 30}
    assert normalize_cadence({"kind": "daily", "time": "07:30", "weekday": "monday"}) == {"kind": "daily", "time": "07:30"}
    assert normalize_cadence({"kind": "weekly", "weekday": "Friday", "time": "18:05"}) == {"kind": "weekly", "weekday": "friday", "time": "18:05"}
    for bad in (
        {"kind": "interval", "minutes": 5},  # below the floor
        {"kind": "interval", "minutes": 7 * 24 * 60 + 1},
        {"kind": "daily", "time": "7:30"},
        {"kind": "daily", "time": "24:00"},
        {"kind": "weekly", "weekday": "someday", "time": "09:00"},
        {"kind": "cron", "expression": "* * * * *"},
        "every minute",
    ):
        with pytest.raises(ScheduleError) as caught:
            normalize_cadence(bad)
        assert caught.value.status == "ERROR_SCHEDULE_CADENCE_INVALID"
    assert classify_error("ERROR_SCHEDULE_CADENCE_INVALID") == "INPUT_INVALID"
    assert classify_error("ERROR_SCHEDULE_NOT_FOUND") == "INPUT_INVALID"


def test_next_time_is_strictly_after_and_in_local_time(utc_clock):
    wednesday_noon = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
    assert next_run_after({"kind": "interval", "minutes": 90}, wednesday_noon) == wednesday_noon + timedelta(minutes=90)
    assert next_run_after({"kind": "daily", "time": "13:15"}, wednesday_noon) == datetime(2026, 12, 9, 13, 15, tzinfo=timezone.utc)
    assert next_run_after({"kind": "daily", "time": "12:00"}, wednesday_noon) == datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    assert next_run_after({"kind": "weekly", "weekday": "wednesday", "time": "12:00"}, wednesday_noon) == datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    assert next_run_after({"kind": "weekly", "weekday": "monday", "time": "08:00"}, wednesday_noon) == datetime(2026, 12, 14, 8, 0, tzinfo=timezone.utc)


def test_a_schedule_owns_a_chat_and_is_audited_without_its_words(cfg):
    schedule = _make(cfg, options={"model_provider": "mock", "model_name": "mock"})
    chat = get_conversation(schedule["conversation_id"], cfg)
    assert chat["title"] == "Scheduled: Nightly build"
    assert schedule["enabled"] is True and schedule["cadence_label"] == "Every 1 hour"
    assert _due(schedule["schedule_id"], cfg) > datetime.now(timezone.utc)
    events = [event for event in load_governance_events(cfg) if event["event"] == "SCHEDULE_CHANGED"]
    assert events[-1]["details"]["action"] == "CREATED"
    assert SECRET_WORDS not in json.dumps(events)


def test_a_due_schedule_sends_its_prompt_once_and_moves_on(cfg, inline_runs):
    schedule = _make(cfg, mode="plan")
    due = _due(schedule["schedule_id"], cfg)
    assert tick(cfg, now=due - timedelta(seconds=1)) == []  # not yet
    happened = tick(cfg, now=due + timedelta(seconds=5))
    assert happened == [{"schedule_id": schedule["schedule_id"], "outcome": "STARTED"}]
    row = list_schedules(cfg)[0]
    run = get_run(row["last_run_id"], cfg)
    assert run["conversation_id"] == schedule["conversation_id"]
    assert run["prompt"] == SECRET_WORDS and run["mode"] == "plan"
    assert run["idempotency_key"] == f"schedule:{schedule['schedule_id']}:{schedules._iso(due)}"
    assert _due(schedule["schedule_id"], cfg) > due
    assert row["last_outcome"] == "STARTED" and row["history"][0]["run_id"] == run["run_id"]
    # The same due time can never start a second run, even if it is submitted again.
    stored = next(item for item in schedules._all(cfg) if item["schedule_id"] == schedule["schedule_id"])
    assert schedules._fire(stored, schedules._iso(due), cfg) == "ALREADY_STARTED"
    assert len(list_runs(conversation_id=schedule["conversation_id"], cfg=cfg)["runs"]) == 1


def test_a_missed_time_is_recorded_not_replayed(cfg):
    schedule = _make(cfg)
    due = _due(schedule["schedule_id"], cfg)
    later = due + timedelta(hours=5)
    assert tick(cfg, now=later) == [{"schedule_id": schedule["schedule_id"], "outcome": "MISSED"}]
    row = list_schedules(cfg)[0]
    assert row["missed_count"] == 1 and row["last_run_id"] is None
    assert row["history"][0]["outcome"] == "MISSED"
    assert _due(schedule["schedule_id"], cfg) > later
    assert list_runs(conversation_id=schedule["conversation_id"], cfg=cfg)["runs"] == []


def test_a_busy_chat_skips_the_time_instead_of_piling_up(cfg, monkeypatch):
    schedule = _make(cfg)

    def busy(*args, **kwargs):
        assert kwargs["require_idle"] is True
        raise RunError("ERROR_RUN_CONFLICTING_ACTIVE", "wrun_waiting")

    monkeypatch.setattr(schedules, "submit_message", busy)
    due = _due(schedule["schedule_id"], cfg)
    assert tick(cfg, now=due) == [{"schedule_id": schedule["schedule_id"], "outcome": "SKIPPED_BUSY"}]
    assert list_schedules(cfg)[0]["last_outcome"] == "SKIPPED_BUSY"


def test_paused_schedules_do_not_fire_and_resume_from_now(cfg):
    schedule = _make(cfg)
    due = _due(schedule["schedule_id"], cfg)
    paused = update_schedule(schedule["schedule_id"], {"enabled": False}, cfg)
    assert paused["enabled"] is False
    assert tick(cfg, now=due + timedelta(minutes=1)) == []
    resumed = update_schedule(schedule["schedule_id"], {"enabled": True}, cfg)
    assert _due(schedule["schedule_id"], cfg) > datetime.now(timezone.utc)
    assert resumed["enabled"] is True
    actions = [event["details"]["action"] for event in load_governance_events(cfg) if event["event"] == "SCHEDULE_CHANGED"]
    assert actions[-2:] == ["PAUSED", "RESUMED"]


def test_a_deleted_chat_pauses_its_schedule(cfg):
    schedule = _make(cfg)
    delete_conversation(schedule["conversation_id"], cfg)
    assert run_now(schedule["schedule_id"], cfg)["outcome"] == "CHAT_DELETED"
    assert list_schedules(cfg)[0]["enabled"] is False


def test_run_now_keeps_the_regular_time(cfg, inline_runs):
    schedule = _make(cfg)
    due = _due(schedule["schedule_id"], cfg)
    result = run_now(schedule["schedule_id"], cfg)
    assert result["outcome"] == "STARTED"
    assert _due(schedule["schedule_id"], cfg) == due


def test_deleting_a_schedule_keeps_its_chat(cfg):
    schedule = _make(cfg)
    assert delete_schedule(schedule["schedule_id"], cfg)["conversation_id"] == schedule["conversation_id"]
    assert list_schedules(cfg) == []
    assert get_conversation(schedule["conversation_id"], cfg) is not None
    with pytest.raises(ScheduleError) as caught:
        delete_schedule(schedule["schedule_id"], cfg)
    assert caught.value.http_status == 404


def test_the_scheduler_thread_is_off_by_default_and_runs_once_per_database(cfg, inline_runs):
    assert cfg.scheduler_enabled is False
    before = {thread.name for thread in threading.enumerate()}
    TestClient(create_app(cfg))
    assert "mucaro-scheduler" not in {thread.name for thread in threading.enumerate()} - before
    schedule = _make(cfg)
    stored = next(item for item in schedules._all(cfg) if item["schedule_id"] == schedule["schedule_id"])
    stored["next_run_at"] = schedules._iso(datetime.now(timezone.utc) - timedelta(seconds=1))
    schedules._store(stored, cfg)
    stop = schedules.start_scheduler(cfg, poll_seconds=0.05)
    try:
        assert stop is not None
        assert schedules.start_scheduler(cfg) is None  # one per database
        for _ in range(100):
            if list_schedules(cfg)[0]["last_outcome"]:
                break
            time.sleep(0.05)
        assert list_schedules(cfg)[0]["last_outcome"] == "STARTED"
    finally:
        schedules.stop_scheduler(cfg)


def test_schedule_api_round_trip(cfg, inline_runs):
    client = TestClient(create_app(cfg))
    created = client.post("/schedules", json={
        "title": "Weekly digest", "prompt": "What changed in my sources this week?", "mode": "ask",
        "cadence": {"kind": "weekly", "weekday": "monday", "time": "08:30"},
        "options": {"model_provider": "mock"},
    })
    assert created.status_code == 200, created.text
    schedule = created.json()["schedule"]
    assert schedule["cadence_label"] == "Mondays at 08:30"
    listed = client.get("/schedules").json()
    assert [row["schedule_id"] for row in listed["schedules"]] == [schedule["schedule_id"]]
    assert listed["scheduler_running"] is False
    patched = client.patch(f"/schedules/{schedule['schedule_id']}", json={"enabled": False, "cadence": {"kind": "daily", "time": "06:00"}})
    assert patched.json()["schedule"]["enabled"] is False and patched.json()["schedule"]["cadence_label"] == "Daily at 06:00"
    ran = client.post(f"/schedules/{schedule['schedule_id']}/run").json()
    assert ran["outcome"] == "STARTED" and ran["schedule"]["last_run_id"]
    bad = client.post("/schedules", json={"title": "x", "prompt": "y", "cadence": {"kind": "interval", "minutes": 5}})
    assert bad.status_code == 400 and bad.json()["detail"]["status"] == "ERROR_SCHEDULE_CADENCE_INVALID"
    missing = client.delete("/schedules/sched_missing")
    assert missing.status_code == 404 and missing.json()["detail"]["category"] == "INPUT_INVALID"
    assert client.delete(f"/schedules/{schedule['schedule_id']}").json()["status"] == "SCHEDULE_DELETED"


def test_schedule_routes_need_the_operator_token(tmp_path):
    settings = make_settings(tmp_path, operator_token="op-token")
    settings.ensure_dirs()
    client = TestClient(create_app(settings))
    assert client.get("/schedules").status_code == 401
    assert client.get("/schedules", headers={"X-Mucaro-Token": "op-token"}).status_code == 200


def test_a_scheduled_run_stops_at_the_approval_card(cfg, server, inline_runs):
    """The model may propose; nobody approves for the person, not even the scheduler. The run waits."""
    _Scripted.script = [_call("source_library.status", {}), _text("Your library holds one source.")]
    schedule = _make(cfg, prompt="how many sources do I have?", options=AGENT)
    due = _due(schedule["schedule_id"], cfg)
    assert tick(cfg, now=due) == [{"schedule_id": schedule["schedule_id"], "outcome": "STARTED"}]
    run = get_run(list_schedules(cfg)[0]["last_run_id"], cfg)
    assert run["state"] == "AWAITING_APPROVAL"
    assert list_schedules(cfg)[0]["last_run_state"] == "AWAITING_APPROVAL"
    # The next time comes while the run still waits: it is skipped, nothing is approved or stacked up.
    later = _due(schedule["schedule_id"], cfg)
    assert tick(cfg, now=later) == [{"schedule_id": schedule["schedule_id"], "outcome": "SKIPPED_BUSY"}]
    assert get_run(run["run_id"], cfg)["state"] == "AWAITING_APPROVAL"
    assert len(list_runs(conversation_id=schedule["conversation_id"], cfg=cfg)["runs"]) == 1
