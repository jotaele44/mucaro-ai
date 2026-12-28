"""Read model for the Mucarito Agent workspace.

Everything here is assembled from the stores the chat already writes: work runs, schedules, tool-call records
and their audit chain, pending questions and execution entries. Nothing is stored, started, approved or
changed here; decisions still go through the existing endpoints, bound to the exact arguments digest.
"""
from __future__ import annotations

from typing import Any

from .config import Settings, settings
from .conversations import list_conversations
from .db import ensure_db, get_connection, list_payloads
from .execution_entry import READY_STATE, ExecutionEntryError, current_conversation_entry_context
from .schedules import list_schedules
from .tools import TOOL_REGISTRY, list_tool_audit_events, list_tool_calls, verify_tool_audit_chain
from .work_runs import RUN_STATES, TERMINAL_STATES, list_runs

OPEN_STATES = [state for state in RUN_STATES if state not in TERMINAL_STATES]
SCHEDULE_TROUBLE = {"FAILED_TO_START", "CHAT_DELETED"}
RECENT_LIMIT = 8
HISTORY_LIMIT = 30


def _titles(cfg: Settings) -> dict[str, str]:
    return {row["conversation_id"]: row.get("title") or "" for row in list_conversations(cfg)}


def _with_title(row: dict[str, Any], titles: dict[str, str]) -> dict[str, Any]:
    conversation_id = row.get("conversation_id")
    return {**row, "conversation_title": titles.get(conversation_id), "conversation_exists": conversation_id in titles}


def _run_conversations(cfg: Settings) -> dict[str, str]:
    with get_connection(cfg.sqlite_path) as conn:
        return {row["run_id"]: row["conversation_id"] for row in conn.execute("SELECT run_id, conversation_id FROM work_runs")}


def _pending_questions(cfg: Settings, titles: dict[str, str]) -> list[dict[str, Any]]:
    rows = [row for row in list_payloads("interactions", cfg.sqlite_path) if row.get("status") == "PENDING"]
    rows.sort(key=lambda row: row.get("created_at") or "")
    return [
        _with_title(
            {
                "interaction_id": row.get("interaction_id"),
                "conversation_id": row.get("conversation_id"),
                "question": row.get("question"),
                "option_count": len(row.get("options") or []),
                "created_at": row.get("created_at"),
            },
            titles,
        )
        for row in rows
        if row.get("conversation_id") in titles
    ]


def _pending_entries(cfg: Settings, titles: dict[str, str]) -> list[dict[str, Any]]:
    """Goal and plan artifacts that are ready and still wait for the person's Proceed or Execute."""
    with get_connection(cfg.sqlite_path) as conn:
        conversation_ids = [row["conversation_id"] for row in conn.execute("SELECT DISTINCT conversation_id FROM execution_entry_artifacts")]
    pending = []
    for conversation_id in conversation_ids:
        if conversation_id not in titles:
            continue
        try:
            context = current_conversation_entry_context(conversation_id, cfg)
        except ExecutionEntryError:
            continue  # a damaged record is reported where it is opened, in its chat; it is never offered for a decision here
        entry = context.get("entry")
        if not entry or context.get("decision") is not None or entry.get("state") != READY_STATE.get(entry.get("mode")):
            continue
        pending.append(_with_title(
            {"artifact_id": entry["artifact_id"], "revision": entry["revision"], "mode": entry["mode"], "state": entry["state"],
             "conversation_id": conversation_id, "title": entry.get("title")},
            titles,
        ))
    return pending


def agent_overview(cfg: Settings = settings) -> dict[str, Any]:
    ensure_db(cfg.sqlite_path)
    titles = _titles(cfg)
    with get_connection(cfg.sqlite_path) as conn:
        counted = {row["state"]: int(row["n"]) for row in conn.execute("SELECT state, COUNT(*) AS n FROM work_runs GROUP BY state")}
    counts = {state: counted.get(state, 0) for state in RUN_STATES}
    active = [_with_title(run, titles) for run in list_runs(states=OPEN_STATES, limit=50, cfg=cfg)["runs"]]
    recent = [_with_title(run, titles) for run in list_runs(states=sorted(TERMINAL_STATES), limit=RECENT_LIMIT, cfg=cfg)["runs"]]
    schedules = list_schedules(cfg)
    upcoming = sorted((row for row in schedules if row.get("enabled") and row.get("next_run_at")), key=lambda row: row["next_run_at"])
    calls = list_tool_calls(cfg)["tool_calls"]
    attention = {
        "approvals": sum(1 for call in calls if call.get("status") == "PENDING_APPROVAL"),
        "questions": len(_pending_questions(cfg, titles)),
        "entries": len(_pending_entries(cfg, titles)),
        "failed_recent": sum(1 for run in recent if run["state"] == "FAILED"),
        "schedule_trouble": sum(1 for row in schedules if row.get("last_outcome") in SCHEDULE_TROUBLE),
    }
    if attention["approvals"] or attention["questions"] or attention["entries"]:
        agent_state = "NEEDS_YOU"
    elif counts["RUNNING"] or counts["QUEUED"]:
        agent_state = "WORKING"
    elif counts["PAUSED"]:
        agent_state = "PAUSED"
    else:
        agent_state = "IDLE"
    return {
        "status": "AGENT_OVERVIEW_OK",
        "agent_state": agent_state,
        "counts": counts,
        "active": active,
        "recent": recent,
        "upcoming": [
            {key: row.get(key) for key in ("schedule_id", "title", "mode", "next_run_at", "cadence_label", "conversation_id", "last_outcome", "missed_count")}
            for row in upcoming[:5]
        ],
        "schedule_count": len(schedules),
        "attention": attention,
        "attention_total": attention["approvals"] + attention["questions"] + attention["entries"] + attention["failed_recent"] + attention["schedule_trouble"],
        # Work advances only while Mucaro is running on this computer; nothing runs in a closed app.
        "scheduler_running": bool(cfg.scheduler_enabled),
    }


def _call_view(call: dict[str, Any], run_conversations: dict[str, str], titles: dict[str, str], receipts: set[str]) -> dict[str, Any]:
    tool = TOOL_REGISTRY.get(str(call.get("tool_name")))
    view = {key: call.get(key) for key in (
        "tool_call_id", "tool_name", "arguments", "arguments_sha256", "status", "reason", "requested_by", "run_id",
        "created_at", "approved_by", "approved_at", "denied_by", "denied_at", "executed_at",
    )}
    view["mutates_state"] = bool(tool.mutates_state) if tool else None
    view["network"] = tool.network if tool else None
    view["conversation_id"] = run_conversations.get(str(call.get("run_id")))
    # Verified means more than executed: the call's execution is on record in a hash-chained audit that checks out.
    view["verified"] = call.get("status") == "EXECUTED" and call.get("tool_call_id") in receipts
    return _with_title(view, titles)


def agent_approvals(cfg: Settings = settings) -> dict[str, Any]:
    """Every decision the agent waits on, and what became of earlier ones: proposed, authorized, executed, verified."""
    ensure_db(cfg.sqlite_path)
    titles = _titles(cfg)
    run_conversations = _run_conversations(cfg)
    chain = verify_tool_audit_chain(cfg)
    chain_ok = chain.get("status") == "TOOL_AUDIT_CHAIN_OK"
    receipts = {
        str(event.get("tool_call_id"))
        for event in list_tool_audit_events(cfg)["events"]
        if chain_ok and event.get("event") == "TOOL_CALL_EXECUTED" and event.get("event_sha256")
    }
    views = [_call_view(call, run_conversations, titles, receipts) for call in list_tool_calls(cfg)["tool_calls"]]
    newest_first = list(reversed(views))
    return {
        "status": "AGENT_APPROVALS_OK",
        "proposed": [view for view in views if view["status"] == "PENDING_APPROVAL"],
        "authorized": [view for view in views if view["status"] in {"APPROVED", "RUNNING"}],
        "executed": [view for view in newest_first if view["status"] == "EXECUTED" and not view["verified"]][:HISTORY_LIMIT],
        "verified": [view for view in newest_first if view["verified"]][:HISTORY_LIMIT],
        "closed": [view for view in newest_first if view["status"] in {"DENIED", "CANCELLED", "FAILED", "INTERRUPTED"}][:HISTORY_LIMIT],
        "questions": _pending_questions(cfg, titles),
        "entries": _pending_entries(cfg, titles),
        "audit_chain": chain,
    }
