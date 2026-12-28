"""Projects: persistent workspaces that link chats, schedules and sources without owning runs or memory."""
from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

from backend.app import db, work_runs
from backend.app.conversations import create_conversation, list_conversations
from backend.app.governance_audit import list_governance_events
from backend.app.main import create_app
from backend.app.memory import list_memory_items
from backend.app.projects import (
    INSTRUCTION_ITEM_CHARS,
    ProjectError,
    create_project,
    delete_project,
    get_project,
    list_projects,
    project_context_items,
    set_link,
    update_project,
)
from backend.app.services import agent_context
from backend.app.work_runs import list_runs, submit_message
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


def test_create_update_and_list_a_project(cfg):
    project = create_project(name="  Coastal   survey ", instructions="Cite the tide tables.", repo={"repo_root": "", "remote_repo": "acme/coast"}, cfg=cfg)
    assert project["name"] == "Coastal survey"
    assert project["repo"] == {"repo_root": None, "remote_repo": "acme/coast"}
    assert (project["conversation_ids"], project["schedule_ids"], project["source_ids"]) == ([], [], [])
    updated = update_project(project["project_id"], {"name": "Coast", "repo": None}, cfg)
    assert (updated["name"], updated["repo"], updated["instructions"]) == ("Coast", None, "Cite the tide tables.")
    assert [row["project_id"] for row in list_projects(cfg)] == [project["project_id"]]
    assert get_project(project["project_id"], cfg) == updated


def test_a_project_needs_a_name_and_bounded_instructions(cfg):
    with pytest.raises(ProjectError) as blank:
        create_project(name="   ", cfg=cfg)
    assert blank.value.status == "ERROR_PROJECT_NAME_REQUIRED"
    with pytest.raises(ProjectError) as long:
        create_project(name="Too much", instructions="x" * 1801, cfg=cfg)
    assert long.value.status == "ERROR_PROJECT_INSTRUCTIONS_TOO_LONG"
    with pytest.raises(ProjectError) as missing:
        get_project("proj_missing", cfg)
    assert (missing.value.status, missing.value.http_status) == ("ERROR_PROJECT_NOT_FOUND", 404)
    assert list_projects(cfg) == []


def test_a_chat_belongs_to_at_most_one_project_and_linking_is_idempotent(cfg):
    chat = create_conversation("Field notes", cfg)["conversation_id"]
    first = create_project(name="First", cfg=cfg)
    second = create_project(name="Second", cfg=cfg)
    linked = set_link(first["project_id"], "conversation", chat, True, cfg)
    assert linked["conversation_ids"] == [chat]
    assert set_link(first["project_id"], "conversation", chat, True, cfg)["conversation_ids"] == [chat]
    with pytest.raises(ProjectError) as taken:
        set_link(second["project_id"], "conversation", chat, True, cfg)
    assert (taken.value.status, taken.value.http_status) == ("ERROR_PROJECT_LINK_TAKEN", 409)
    with pytest.raises(ProjectError) as unknown:
        set_link(second["project_id"], "conversation", "conv_nope", True, cfg)
    assert (unknown.value.status, unknown.value.http_status) == ("ERROR_PROJECT_LINK_NOT_FOUND", 404)
    with pytest.raises(ProjectError) as kind:
        set_link(second["project_id"], "folder", chat, True, cfg)
    assert kind.value.status == "ERROR_PROJECT_LINK_KIND"
    assert set_link(first["project_id"], "conversation", chat, False, cfg)["conversation_ids"] == []
    assert set_link(second["project_id"], "conversation", chat, True, cfg)["conversation_ids"] == [chat]


def test_project_instructions_reach_the_linked_chat_through_memory_selection_only(cfg):
    chat = create_conversation("Survey", cfg)["conversation_id"]
    other = create_conversation("Unrelated", cfg)["conversation_id"]
    words = " ".join(f"rule{index}" for index in range(120))  # longer than one memory item shows a model
    project = create_project(name="Coast", instructions=words, cfg=cfg)
    set_link(project["project_id"], "conversation", chat, True, cfg)

    items = project_context_items(chat, cfg)
    assert len(items) > 1 and all(len(item["content"]) <= INSTRUCTION_ITEM_CHARS for item in items)
    assert " ".join(item["content"] for item in items) == f"Project “Coast”: {words}"
    assert project_context_items(other, cfg) == [] and project_context_items(None, cfg) == []

    selected = agent_context("what are the rules", conversation_scope_id=chat, cfg=cfg)["memory_context"]
    assert [row["memory_id"] for row in selected] == [item["memory_id"] for item in items]
    assert agent_context("what are the rules", conversation_scope_id=other, cfg=cfg)["memory_context"] == []
    # No second memory store: nothing was written to saved memory.
    assert list_memory_items(cfg)["memories"] == []

    update_project(project["project_id"], {"instructions": ""}, cfg)
    assert project_context_items(chat, cfg) == []


def test_deleting_a_project_keeps_its_chats_and_runs(cfg):
    chat = create_conversation("Kept", cfg)["conversation_id"]
    project = create_project(name="Temporary", cfg=cfg)
    set_link(project["project_id"], "conversation", chat, True, cfg)
    run = submit_message(chat, "/status", cfg=cfg)["run"]
    delete_project(project["project_id"], cfg)
    assert list_projects(cfg) == []
    assert [row["conversation_id"] for row in list_conversations(cfg)] == [chat]
    assert [row["run_id"] for row in list_runs(cfg=cfg)["runs"]] == [run["run_id"]]


def test_changes_are_audited_without_the_instruction_words(cfg):
    chat = create_conversation("Audited", cfg)["conversation_id"]
    project = create_project(name="Quiet", instructions="never-log-this-phrase", cfg=cfg)
    set_link(project["project_id"], "conversation", chat, True, cfg)
    delete_project(project["project_id"], cfg)
    events = list_governance_events(cfg, event="PROJECT_CHANGED")["events"]
    assert [event["details"]["action"] for event in events] == ["CREATED", "LINKED", "DELETED"]
    assert events[0]["details"]["has_instructions"] is True
    assert "never-log-this-phrase" not in repr(events)


def test_project_routes_and_task_history(cfg):
    client = TestClient(create_app(cfg))
    chat = create_conversation("Routed", cfg)["conversation_id"]
    elsewhere = create_conversation("Elsewhere", cfg)["conversation_id"]
    created = client.post("/projects", json={"name": "Routed project", "instructions": "Keep it short."}).json()
    assert created["status"] == "PROJECT_CREATED"
    project_id = created["project"]["project_id"]
    assert client.get(f"/projects/{project_id}/runs").json()["runs"] == []
    link = client.post(f"/projects/{project_id}/links", json={"kind": "conversation", "id": chat, "linked": True})
    assert link.json()["project"]["conversation_ids"] == [chat]
    inside = submit_message(chat, "/status", cfg=cfg)["run"]
    submit_message(elsewhere, "/status", cfg=cfg)
    history = client.get(f"/projects/{project_id}/runs").json()
    assert [run["run_id"] for run in history["runs"]] == [inside["run_id"]]
    assert client.patch(f"/projects/{project_id}", json={"name": "Renamed"}).json()["project"]["name"] == "Renamed"
    assert client.patch(f"/projects/{project_id}", json={"name": "Renamed"}).json()["project"]["instructions"] == "Keep it short."
    assert client.get("/projects").json()["projects"][0]["name"] == "Renamed"
    assert client.post("/projects", json={"name": " "}).status_code == 400
    assert client.get("/projects/proj_missing").status_code == 404
    assert client.post(f"/projects/{project_id}/links", json={"kind": "conversation", "id": "conv_nope", "linked": True}).status_code == 404
    assert client.delete(f"/projects/{project_id}").json()["status"] == "PROJECT_DELETED"
    assert client.get("/projects").json()["projects"] == []


def test_project_routes_require_the_app_token(tmp_path):
    settings = make_settings(tmp_path, operator_token="t" * 40)
    settings.ensure_dirs()
    client = TestClient(create_app(settings))
    assert client.get("/projects").status_code == 401
    assert client.post("/projects", json={"name": "Nope"}).status_code == 401
    assert client.get("/agent/overview").status_code == 401
    assert client.get("/agent/approvals").status_code == 401


def test_a_version_5_database_gains_the_projects_table_and_keeps_its_rows(tmp_path):
    cfg = make_settings(tmp_path)
    cfg.ensure_dirs()
    db.init_db(cfg.sqlite_path)
    chat = create_conversation("Before the upgrade", cfg)["conversation_id"]
    with sqlite3.connect(cfg.sqlite_path) as conn:
        conn.execute("DROP TABLE projects")
        conn.execute("UPDATE schema_meta SET value = '5' WHERE key = 'schema_version'")
    db._INITIALIZED_PATHS.discard(str(cfg.sqlite_path.resolve()))
    db.init_db(cfg.sqlite_path)
    assert db.schema_version(cfg.sqlite_path) == db.SCHEMA_VERSION == 6
    assert [row["conversation_id"] for row in list_conversations(cfg)] == [chat]
    assert create_project(name="After the upgrade", cfg=cfg)["name"] == "After the upgrade"
