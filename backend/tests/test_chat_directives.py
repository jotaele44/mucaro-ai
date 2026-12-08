"""Chat shorthand: ALL-CAPS directives, /skill commands and @plugin mentions."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from backend.app import work_runs
from backend.app.chat_directives import (
    DirectiveError,
    apply_directive,
    extract_directive,
    find_mentions,
    parse_directive_line,
    resolve_skill,
)
from backend.app.conversations import create_conversation
from backend.app.main import create_app
from backend.app.next_vector import propose_next_vector
from backend.app.plugin_intake import stage_plugin
from backend.app.skill_runtime import list_skill_mounts
from backend.app.tools import approve_tool_call, list_tool_calls
from backend.app.work_runs import get_run, list_run_events, resume_waiting_run, submit_message
from backend.tests.test_api import make_settings
from backend.tests.test_plugin_intake import manifest, package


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


@pytest.fixture()
def conversation(cfg):
    return create_conversation("Shorthand", cfg)["conversation_id"]


def _events(run_id, cfg, kind):
    return [event["data"] for event in list_run_events(run_id, cfg=cfg) if event["type"] == kind]


# --- parsing ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("line", "mode", "effort"),
    [
        ("PLAN", "plan", None),
        ("PLAN MAX", "plan", "max"),
        ("RUN", "ask", None),
        ("RUN AUTO", "auto", None),
        ("RUN MAX AUTO", "auto", "max"),
        ("RUN+MAX+AUTO", "auto", "max"),
        ("  AUTO  ", "auto", None),
        ("MAX", None, "max"),
        ("ASK", "ask", None),
    ],
)
def test_directive_lines(line, mode, effort):
    directive = parse_directive_line(line)
    assert directive["mode"] == mode and directive["effort"] == effort


@pytest.mark.parametrize("line", ["Plan max", "plan", "RUN apt-get install", "PLEASE RUN", "WHAT IS THIS?", "PLANS", "", "RUN-AUTO-" * 9])
def test_ordinary_text_is_not_a_directive(line):
    assert parse_directive_line(line) is None


@pytest.mark.parametrize("line", ["PLAN AUTO", "RUN PLAN", "ASK AUTO"])
def test_contradicting_words_are_an_error(line):
    with pytest.raises(DirectiveError):
        parse_directive_line(line)


def test_only_the_first_or_last_line_is_read():
    directive, rest, _ = extract_directive("PLAN MAX\nRefactor the ingestion module.")
    assert directive["text"] == "PLAN MAX" and rest == "Refactor the ingestion module."
    directive, rest, _ = extract_directive("Refactor the ingestion module.\n\nRUN AUTO")
    assert directive["mode"] == "auto" and rest == "Refactor the ingestion module."
    directive, rest, _ = extract_directive("First line\nRUN AUTO\nlast line")
    assert directive is None and rest == "First line\nRUN AUTO\nlast line"


def test_max_turns_the_agent_on_and_widens_retrieval():
    mode, options = apply_directive(parse_directive_line("RUN MAX AUTO"), "ask", {"top_k": 5})
    assert mode == "auto" and options == {"top_k": 12, "agent": True, "effort": "max"}
    mode, options = apply_directive(None, "ask", {"top_k": 5})
    assert mode == "ask" and options == {"top_k": 5}


def test_mentions_ignore_email_addresses():
    assert find_mentions("use @acme.style-guide and mail me at a@b.com, @acme.style-guide") == ["acme.style-guide"]
    assert find_mentions("@nodot is not a plugin id") == []


def test_skills_resolve_by_full_id_or_short_name():
    skills = [{"skill_id": "mucaro/health"}, {"skill_id": "mucaro/local-worker-health"}]
    assert resolve_skill("/health", skills)["skill_id"] == "mucaro/health"
    assert resolve_skill("/MUCARO/HEALTH", skills)["skill_id"] == "mucaro/health"
    assert resolve_skill("/nope", skills) is None


# --- runs ------------------------------------------------------------------------------------------


def test_plan_directive_overrides_the_composer_mode(cfg, conversation):
    run = submit_message(conversation, "PLAN\n/status", mode="auto", cfg=cfg)["run"]
    run = get_run(run["run_id"], cfg)
    assert run["outcome"] == "PLAN_ONLY" and run["mode"] == "plan" and run["requested_mode"] == "auto"
    assert list_tool_calls(cfg)["tool_calls"] == []
    assert _events(run["run_id"], cfg, "run_started")[0]["directive"]["text"] == "PLAN"


def test_run_auto_preapproves_local_read_only_tools_only(cfg, conversation):
    run = submit_message(conversation, "/status\n/fetch https://example.com\nRUN AUTO", mode="ask", cfg=cfg)["run"]
    calls = {call["tool_name"]: call["status"] for call in list_tool_calls(cfg)["tool_calls"]}
    assert calls["source_library.status"] != "PENDING_APPROVAL"
    assert calls["web.fetch"] == "PENDING_APPROVAL"  # the network still asks
    assert get_run(run["run_id"], cfg)["mode"] == "auto"


def test_a_directive_alone_asks_the_model_to_carry_on(cfg, conversation):
    run = submit_message(conversation, "PLAN MAX", cfg=cfg)["run"]
    plan = _events(run["run_id"], cfg, "plan")[0]
    assert plan["mode"] == "plan" and plan["goal"].startswith("Plan the next steps")
    assert get_run(run["run_id"], cfg)["options"]["effort"] == "max"


def test_conflicting_directive_is_reported_not_sent(cfg, conversation):
    run = submit_message(conversation, "/status\nPLAN AUTO", mode="plan", cfg=cfg)["run"]
    warnings = _events(run["run_id"], cfg, "warning")
    assert any(item["status"] == "ERROR_DIRECTIVE_CONFLICT" for item in warnings)
    assert get_run(run["run_id"], cfg)["mode"] == "plan"


def test_slash_skill_runs_through_the_approval_gate(cfg, conversation):
    run = submit_message(conversation, "/intelligence-plane-health", mode="auto", cfg=cfg)["run"]
    assert run["state"] == "AWAITING_APPROVAL"  # skill.run changes state, so even Auto asks
    request = _events(run["run_id"], cfg, "approval_request")[0]
    assert request["tool_name"] == "skill.run" and request["arguments"]["skill_id"] == "mucaro/intelligence-plane-health"
    assert list_skill_mounts(cfg)["mounts"] == []  # nothing is mounted before approval
    approve_tool_call(request["tool_call_id"], cfg=cfg, expected_arguments_sha256=request["arguments_sha256"])
    resume_waiting_run(run["run_id"], cfg)
    assert get_run(run["run_id"], cfg)["state"] == "COMPLETED"
    result = next(call for call in list_tool_calls(cfg)["tool_calls"] if call["tool_name"] == "skill.run")
    assert result["status"] == "EXECUTED", result
    assert list_skill_mounts(cfg)["mounts"][0]["state"] == "ACTIVE"


def test_unknown_slash_is_still_a_warning(cfg, conversation):
    run = submit_message(conversation, "/does-not-exist", cfg=cfg)["run"]
    assert any(item["detail"] == "/does-not-exist" for item in _events(run["run_id"], cfg, "warning"))


def test_plugin_mention_attaches_its_reference_text(cfg, conversation):
    stage_plugin(package(manifest(plugin_id="acme.style-guide")), cfg=cfg)
    run = submit_message(conversation, "Summarize this using @acme.style-guide", mode="plan", cfg=cfg)["run"]
    plan = _events(run["run_id"], cfg, "plan")[0]
    assert any(step["step"] == "attach @acme.style-guide 1.0.0 reference" for step in plan["steps"])
    run = submit_message(conversation, "Summarize this using @acme.style-guide", cfg=cfg)["run"]
    stored = get_run(run["run_id"], cfg)
    assert "No external network required." in stored["question"]
    assert stored["plugins"] == [{"plugin_id": "acme.style-guide", "version": "1.0.0"}]


def test_unknown_plugin_mention_is_a_warning(cfg, conversation):
    run = submit_message(conversation, "Ask @nobody.here", mode="plan", cfg=cfg)["run"]
    assert any(item["status"] == "WARN_UNKNOWN_PLUGIN" for item in _events(run["run_id"], cfg, "warning"))


def test_palette_lists_directives_commands_skills_and_plugins(cfg):
    stage_plugin(package(manifest(plugin_id="acme.style-guide")), cfg=cfg)
    palette = work_runs.chat_palette(cfg)
    assert {row["directive"] for row in palette["directives"]} >= {"PLAN", "RUN AUTO", "PLAN MAX"}
    assert any(row["command"] == "/status" for row in palette["commands"])
    assert any(row["command"] == "/intelligence-plane-health" for row in palette["skills"])
    assert palette["plugins"][0]["mention"] == "@acme.style-guide"
    client = TestClient(create_app(cfg))
    response = client.get("/work-runs/palette")
    assert response.status_code in {200, 401}


# --- a model-suggested relay may not carry shorthand -------------------------------------------------


@pytest.mark.parametrize(("line", "reason"), [("RUN AUTO", "DIRECTIVE"), ("PLAN AUTO", "DIRECTIVE"), ("USE @acme.style-guide", "PLUGIN_MENTION")])
def test_relay_blocks_carrying_shorthand_are_rejected(line, reason):
    answer = f"Done.\n\n```text\nNEXT VECTOR:\nCONTINUE\n→ VERIFY\n{line}\n```"
    proposal, status = propose_next_vector(answer, work_run_id="wrun_0123456789abcdef", model_provider="local", model_name="qwen3:14b")
    assert proposal is None and status == f"NEXT_VECTOR_REJECTED_{reason}"
