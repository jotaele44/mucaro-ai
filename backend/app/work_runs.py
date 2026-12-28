"""Conversational execution bus.

Every message a user sends becomes a *work run*: a persisted state machine
whose progress is an append-only, ordered event log. The UI renders that log
as the chronological work feed (TGT-002) and can resume from any sequence
number after a reconnect.

States::

    QUEUED -> RUNNING -> (AWAITING_APPROVAL | AWAITING_INPUT) -> RUNNING
           -> COMPLETED | FAILED | INTERRUPTED
    QUEUED -> CANCELLED
    RUNNING | AWAITING_APPROVAL | AWAITING_INPUT -> PAUSED -> (the state it was paused from)

Guarantees (MOB F02-F04, F07-F09, F13-F16, F18; TGT-014, TGT-018):

- One active run per conversation; later messages queue FIFO and are
  dequeued exactly once. Queued messages can be edited or cancelled.
- A client-supplied idempotency key returns the original run on retry.
- Tool actions go through the same approval-gated tool runtime as the API;
  approvals bind to the call. ``auto`` mode may pre-approve only local,
  non-mutating tools; everything else still waits for the user.
- Tool outcomes (executed, failed, denied, cancelled) are reported one per
  call and aggregated from the call records, never from narration.
- A failed action is never retried implicitly; retry asks the user and
  creates a new call that needs a fresh approval. Successful calls are not
  repeated.
- Stop halts before the next step and records INTERRUPTED, listing any
  call that was in flight. A process restart marks RUNNING runs
  INTERRUPTED; runs waiting on approval or input resume after restart.
- An answer that closes with a NEXT VECTOR block yields a ``next_vector``
  event: a proposal the user may start as the next message. It is data.
  Nothing here submits it, and it approves nothing (see ``next_vector``).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import time
from collections.abc import AsyncIterator, Iterator
from typing import Any

from .chat_directives import (
    DIRECTIVE_ONLY_QUESTIONS,
    MAX_EFFORT_STEP_MULTIPLIER,
    apply_directive,
    directive_vocabulary,
    extract_directive,
    find_mentions,
    plugin_context_block,
    resolve_skill,
)
from .config import Settings, settings
from .context_usage import ContextUsageError, build_context_usage_status
from .conversations import append_turns, build_conversation_context, get_conversation, set_conversation_repo
from .db import ensure_db, get_connection
from .error_categories import classify_error
from .execution_records import build_run_manifest
from . import agent_loop
from .narration_check import NARRATION_WARNING, narration_conflicts
from .attachments import MAX_ATTACHMENTS_PER_MESSAGE, AttachmentError, get_attachment, model_blocks, reference_block
from .model_router import MODEL_PROVIDER_SPECS, ModelProviderError, context_tokens_for, generate_turn, supports_tool_calls
from .mcp_servers import agent_tools as mcp_agent_tools
from .model_routing_policy import ModelRoutingError, plan_model_route
from .next_vector import STATUS_ABSENT as NEXT_VECTOR_ABSENT
from .next_vector import STATUS_ECHO as NEXT_VECTOR_ECHO
from .next_vector import propose_next_vector
from .plugin_intake import PluginIntakeError, list_plugins, read_plugin_text
from .skill_runtime import list_skills
from .response_flow import (
    InteractionError,
    build_response_envelope,
    create_interaction,
    dismiss_interaction,
    get_interaction,
    get_pending_interaction,
    make_artifact_part,
    make_question_part,
    make_task_receipt_part,
    make_text_part,
    make_tool_call_part,
    make_tool_result_part,
)
from .services import agent_context, answer_question, describe_blocked_route
from .tools import (
    TOOL_REGISTRY,
    ToolRuntimeError,
    approve_tool_call,
    cancel_tool_call,
    list_tool_calls,
    request_tool_call,
    run_tool_call,
    summarize_tool_calls,
)
from .utils import stable_id, utc_now

RUN_STATES = ("QUEUED", "RUNNING", "AWAITING_APPROVAL", "AWAITING_INPUT", "PAUSED", "COMPLETED", "FAILED", "CANCELLED", "INTERRUPTED")
# A paused run keeps its conversation's one active slot, so later messages stay queued behind it in order.
ACTIVE_STATES = {"RUNNING", "AWAITING_APPROVAL", "AWAITING_INPUT", "PAUSED"}
WAITING_STATES = {"AWAITING_APPROVAL", "AWAITING_INPUT"}
RETRYABLE_STATES = {"FAILED", "INTERRUPTED", "CANCELLED"}
TERMINAL_STATES = {"COMPLETED", "FAILED", "CANCELLED", "INTERRUPTED"}
MODES = {
    "plan": "Show the plan and proposed actions; execute nothing.",
    "ask": "Ask before every action (default).",
    "auto": "Pre-approve local read-only actions; anything that changes state or uses the network still asks.",
}
EVENT_TYPES = {
    "queued", "run_started", "route", "plan", "tool_call", "approval_request", "tool_started", "tool_result",
    "tool_summary", "question", "question_resolved", "retry_requested", "user_note", "retrieval", "text_delta",
    "citation", "artifact", "warning", "error", "interrupted", "cancelled", "final", "agent_step", "context",
    "next_vector", "subagent", "paused", "resumed",
}
FINISHED_CALL_STATES = {"EXECUTED", "FAILED", "DENIED", "CANCELLED", "INTERRUPTED"}
MAX_PROMPT_CHARS = 20_000
TEXT_DELTA_CHARS = 160

# Slash commands are explicit user-invoked tool requests. A model can only propose calls (see _phase_agent).
COMMANDS: dict[str, dict[str, Any]] = {
    "/status": {"tool": "source_library.status", "usage": "/status", "arg": None},
    "/audit": {"tool": "product.audit", "usage": "/audit", "arg": None},
    "/memory": {"tool": "memory.list", "usage": "/memory", "arg": None},
    "/repo": {"tool": "coding.repo_status", "usage": "/repo <repo_root>", "arg": "repo_root"},
    "/diff": {"tool": "coding.diff", "usage": "/diff <repo_root>", "arg": "repo_root"},
    "/fetch": {"tool": "web.fetch", "usage": "/fetch <url>", "arg": "url"},
    "/render": {"tool": "web.render", "usage": "/render <url>", "arg": "url", "extra": {"allow_rendered_browser": True}},
    "/search": {"tool": "web.search", "usage": "/search <query>", "arg": "query", "extra": {"allow_live_search": True}},
}

_EXECUTION_MODE = {"mode": "thread"}
_RUN_LOCKS: dict[str, threading.Lock] = {}
_RUN_KICKS: set[str] = set()
_LOCKS_GUARD = threading.Lock()
_CONVERSATION_DISPATCH_LOCK = threading.Lock()
# Bumped after every committed write so event streams in this process wake at once instead of
# waiting out their poll interval; writers in other processes are still seen by the poll.
_EVENTS_COMMITTED = threading.Condition()
_COMMIT_GENERATION = [0]
# Async streams register here so a commit wakes them on their own event loop without holding a thread.
_ASYNC_WAITERS: set[_AsyncCommitWaiter] = set()
_ASYNC_WAITERS_GUARD = threading.Lock()


class _AsyncCommitWaiter:
    """An asyncio.Event that a commit in any thread sets through its loop's call_soon_threadsafe."""

    def __init__(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.event = asyncio.Event()
        with _ASYNC_WAITERS_GUARD:
            _ASYNC_WAITERS.add(self)

    def close(self) -> None:
        with _ASYNC_WAITERS_GUARD:
            _ASYNC_WAITERS.discard(self)

    async def wait(self, timeout: float) -> None:
        try:
            await asyncio.wait_for(self.event.wait(), timeout=timeout)
        except TimeoutError:
            pass


def _wake_async_waiters() -> None:
    with _ASYNC_WAITERS_GUARD:
        waiters = list(_ASYNC_WAITERS)
    for waiter in waiters:
        try:
            waiter.loop.call_soon_threadsafe(waiter.event.set)
        except RuntimeError:  # loop already closed; the stream's finally will unregister it
            pass


class RunError(RuntimeError):
    def __init__(self, status: str, detail: str) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


def set_execution_mode(mode: str) -> None:
    """'thread' runs steps in a background thread (app); 'inline' runs them in the caller (tests)."""
    if mode not in {"thread", "inline"}:
        raise ValueError(mode)
    _EXECUTION_MODE["mode"] = mode


def available_modes() -> dict[str, Any]:
    commands = []
    for name, spec in COMMANDS.items():
        tool = TOOL_REGISTRY[spec["tool"]]
        commands.append(
            {
                "command": name,
                "usage": spec["usage"],
                "tool": spec["tool"],
                "network": tool.network,
                "mutates_state": tool.mutates_state,
                "auto_approvable": _auto_approvable(spec["tool"]),
            }
        )
    return {"status": "RUN_MODES_OK", "default_mode": "ask", "modes": [{"mode": key, "description": value} for key, value in MODES.items()], "commands": commands}


def _agent_enabled(run: dict[str, Any], question: str | None = None) -> bool:
    """The chat's model may propose tools: opted in, there is a message to answer, and the provider can."""
    options = run.get("options") or {}
    agent = run.get("agent") or {}
    text = run.get("question") if question is None else question
    return bool(options.get("agent")) and bool(text) and not agent.get("final") and not agent.get("disabled") \
        and supports_tool_calls(options.get("model_provider"))


def _auto_approvable(tool_name: str) -> bool:
    tool = TOOL_REGISTRY.get(tool_name)
    return tool is not None and not tool.mutates_state and tool.network == "none"


# --- persistence --------------------------------------------------------------


_MANIFEST_STATE = {
    "QUEUED": "PLANNING",
    "RUNNING": "EXECUTING",
    "AWAITING_APPROVAL": "READY_FOR_APPROVAL",
    "AWAITING_INPUT": "BLOCKED",
    "PAUSED": "BLOCKED",
    "COMPLETED": "COMPLETE",
    "FAILED": "FAILED",
    "CANCELLED": "BLOCKED",
    "INTERRUPTED": "BLOCKED",
}


def _project_run_manifest(run: dict[str, Any]) -> dict[str, Any]:
    state = str(run.get("state") or "")
    manifest_state = _MANIFEST_STATE.get(state)
    if manifest_state is None:
        raise RunError("ERROR_RUN_MANIFEST_STATE", f"unsupported run state for manifest: {state}")
    outputs = []
    for key in ("answer_run_id", "outcome"):
        value = run.get(key)
        if isinstance(value, str) and value:
            outputs.append(f"{key}:{value}")
    errors = []
    error = run.get("error")
    if isinstance(error, dict):
        status = str(error.get("status") or "ERROR")
        detail = str(error.get("detail") or "")
        errors.append(f"{status}:{detail}" if detail else status)
    return build_run_manifest(
        run_id=str(run["run_id"]),
        task_id=str(run["conversation_id"]),
        state=manifest_state,
        inputs=[str(run.get("prompt") or "")],
        outputs=outputs,
        errors=errors,
        started_at=str(run.get("started_at") or run.get("created_at") or ""),
        completed_at=str(run.get("finished_at")) if run.get("finished_at") else None,
    )


def _row_to_run(row: Any) -> dict[str, Any]:
    run = json.loads(row["payload_json"])
    run["state"] = row["state"]
    run["version"] = row["version"]
    run["queue_seq"] = row["queue_seq"]
    projected = _project_run_manifest(run)
    stored = run.get("run_manifest")
    # The state column is the authoritative, version-guarded run state (recovery paths observe it
    # ahead of the payload), so the manifest state is always re-projected from it. Every other
    # manifest field is derived from the same payload and must match what was persisted.
    if stored is not None and (
        not isinstance(stored, dict)
        or {key: value for key, value in stored.items() if key != "state"}
        != {key: value for key, value in projected.items() if key != "state"}
    ):
        raise RunError("ERROR_RUN_MANIFEST_DRIFT", f"stored run manifest drifted: {run['run_id']}")
    run["run_manifest"] = projected
    return run


def _load(conn: Any, run_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM work_runs WHERE run_id = ?", (run_id,)).fetchone()
    if row is None:
        raise RunError("ERROR_RUN_NOT_FOUND", f"Run not found: {run_id}")
    return _row_to_run(row)


def _save(conn: Any, run: dict[str, Any]) -> dict[str, Any]:
    """Optimistic write: fails if another writer moved the run since it was loaded."""
    run["updated_at"] = utc_now()
    run["run_manifest"] = _project_run_manifest(run)
    body = {key: value for key, value in run.items() if key not in {"state", "version", "queue_seq"}}
    cursor = conn.execute(
        "UPDATE work_runs SET state = ?, version = version + 1, payload_json = ? WHERE run_id = ? AND version = ?",
        (run["state"], json.dumps(body, ensure_ascii=False, sort_keys=True), run["run_id"], run["version"]),
    )
    if cursor.rowcount != 1:
        raise RunError("ERROR_RUN_VERSION_CONFLICT", f"Run changed concurrently: {run['run_id']}")
    run["version"] += 1
    return run


def _emit(conn: Any, run_id: str, event_type: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
    if event_type not in EVENT_TYPES:
        raise RunError("ERROR_RUN_EVENT_TYPE", event_type)
    row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS seq FROM run_events WHERE run_id = ?", (run_id,)).fetchone()
    seq = int(row["seq"]) + 1
    event = {"run_id": run_id, "seq": seq, "type": event_type, "created_at": utc_now(), "data": data or {}}
    conn.execute(
        "INSERT INTO run_events (run_id, seq, event_type, payload_json) VALUES (?, ?, ?, ?)",
        (run_id, seq, event_type, json.dumps(event, ensure_ascii=False, sort_keys=True)),
    )
    return event


class _Tx:
    """BEGIN IMMEDIATE transaction: serializes writers across threads and processes."""

    def __init__(self, cfg: Settings) -> None:
        self.cfg = cfg

    def __enter__(self) -> Any:
        self.conn = get_connection(self.cfg.sqlite_path)
        self.conn.isolation_level = None
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        try:
            self.conn.execute("ROLLBACK" if exc_type else "COMMIT")
        finally:
            self.conn.close()
        if not exc_type:
            with _EVENTS_COMMITTED:
                _COMMIT_GENERATION[0] += 1
                _EVENTS_COMMITTED.notify_all()
            _wake_async_waiters()


def get_run(run_id: str, cfg: Settings = settings) -> dict[str, Any]:
    ensure_db(cfg.sqlite_path)
    with get_connection(cfg.sqlite_path) as conn:
        return _load(conn, run_id)


def list_run_events(run_id: str, *, after_seq: int = 0, limit: int = 500, cfg: Settings = settings) -> list[dict[str, Any]]:
    ensure_db(cfg.sqlite_path)
    with get_connection(cfg.sqlite_path) as conn:
        _load(conn, run_id)
        rows = conn.execute(
            "SELECT payload_json FROM run_events WHERE run_id = ? AND seq > ? ORDER BY seq ASC LIMIT ?",
            (run_id, after_seq, max(1, min(limit, 5000))),
        ).fetchall()
    return [json.loads(row["payload_json"]) for row in rows]


def _run_calls(run: dict[str, Any], cfg: Settings) -> list[dict[str, Any]]:
    wanted = run.get("tool_call_ids", [])
    by_id = {call["tool_call_id"]: call for call in list_tool_calls(cfg)["tool_calls"] if call["tool_call_id"] in set(wanted)}
    return [by_id[call_id] for call_id in wanted if call_id in by_id]


def summarize_run(run: dict[str, Any], cfg: Settings = settings) -> dict[str, Any]:
    """Background-task view (F18): metrics come from receipts and the event log."""
    calls = _run_calls(run, cfg)
    with get_connection(cfg.sqlite_path) as conn:
        count = conn.execute("SELECT COUNT(*) AS n FROM run_events WHERE run_id = ?", (run["run_id"],)).fetchone()["n"]
    return {
        "run_id": run["run_id"],
        "conversation_id": run["conversation_id"],
        "state": run["state"],
        "version": run["version"],
        "mode": run.get("mode"),
        "prompt_preview": run.get("prompt", "")[:120],
        "created_at": run.get("created_at"),
        "started_at": run.get("started_at"),
        "finished_at": run.get("finished_at"),
        "outcome": run.get("outcome"),
        "error": run.get("error"),
        "pause_requested": bool(run.get("pause_requested")) and run["state"] == "RUNNING",
        "paused_from": run.get("paused_from"),
        "paused_at": run.get("paused_at"),
        "retry_of": run.get("retry_of"),
        "context_usage": run.get("context_usage"),
        "tool_summary": summarize_tool_calls(calls),
        # Subagents this run started: number, state, steps and how many actions each proposed; never the task text.
        "subagents": [{"n": child["n"], "status": child.get("status"), "steps": child.get("step", 0),
                       "tool_calls": len(child.get("proposed_call_ids") or [])}
                      for child in (run.get("agent") or {}).get("children") or []],
        "event_count": int(count),
        "queue_seq": run["queue_seq"],
    }


def list_runs(
    *,
    conversation_id: str | None = None,
    conversation_ids: list[str] | None = None,
    states: list[str] | None = None,
    limit: int = 20,
    before_seq: int | None = None,
    cfg: Settings = settings,
) -> dict[str, Any]:
    ensure_db(cfg.sqlite_path)
    clauses: list[str] = []
    params: list[Any] = []
    if conversation_id:
        clauses.append("conversation_id = ?")
        params.append(conversation_id)
    if conversation_ids is not None:
        clauses.append(f"conversation_id IN ({','.join('?' for _ in conversation_ids)})" if conversation_ids else "0")
        params.extend(conversation_ids)
    if states:
        clauses.append(f"state IN ({','.join('?' for _ in states)})")
        params.extend(states)
    if before_seq is not None:
        clauses.append("queue_seq < ?")
        params.append(before_seq)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    limit = max(1, min(limit, 100))
    with get_connection(cfg.sqlite_path) as conn:
        rows = conn.execute(f"SELECT * FROM work_runs {where} ORDER BY queue_seq DESC LIMIT ?", (*params, limit + 1)).fetchall()
    runs = [_row_to_run(row) for row in rows[:limit]]
    return {
        "status": "RUNS_OK",
        "runs": [summarize_run(run, cfg) for run in runs],
        "next_before_seq": runs[-1]["queue_seq"] if len(rows) > limit else None,
    }


_IDLE_ACTIVITY: dict[str, Any] = {
    "state": "IDLE", "queued": 0, "last_finished_run_id": None, "last_finished_state": None,
    "last_finished_at": None, "next_vector_ready": False,
}


def idle_activity() -> dict[str, Any]:
    return dict(_IDLE_ACTIVITY)


def conversation_activity(cfg: Settings = settings) -> dict[str, dict[str, Any]]:
    """Thread-list status for every existing conversation that has runs.

    Read from the indexed state columns; only each conversation's newest finished run is decoded.
    Runs outlive a deleted conversation as receipts, so they are filtered out here.
    ``next_vector_ready`` means that run completed with a proposal and nothing is active or queued,
    so the thread is waiting on the user's next relay. It reports state; it starts nothing.
    """
    ensure_db(cfg.sqlite_path)
    activity: dict[str, dict[str, Any]] = {}
    with get_connection(cfg.sqlite_path) as conn:
        counts = conn.execute(
            "SELECT conversation_id, state, COUNT(*) AS n FROM work_runs "
            "WHERE state IN ('QUEUED','RUNNING','AWAITING_APPROVAL','AWAITING_INPUT','PAUSED') "
            "AND conversation_id IN (SELECT conversation_id FROM conversations) GROUP BY conversation_id, state"
        ).fetchall()
        finished = conn.execute(
            "SELECT w.conversation_id, w.run_id, w.state, w.payload_json, "
            "EXISTS(SELECT 1 FROM run_events e WHERE e.run_id = w.run_id AND e.event_type = 'next_vector') AS has_vector "
            "FROM work_runs w JOIN ("
            "  SELECT conversation_id, MAX(queue_seq) AS queue_seq FROM work_runs "
            "  WHERE state IN ('COMPLETED','FAILED','INTERRUPTED') "
            "  AND conversation_id IN (SELECT conversation_id FROM conversations) GROUP BY conversation_id"
            ") newest ON newest.conversation_id = w.conversation_id AND newest.queue_seq = w.queue_seq"
        ).fetchall()
    for row in counts:
        item = activity.setdefault(row["conversation_id"], idle_activity())
        if row["state"] == "QUEUED":
            item["queued"] = int(row["n"])
        else:
            item["state"] = row["state"]
    for item in activity.values():
        if item["state"] == "IDLE" and item["queued"]:
            item["state"] = "QUEUED"
    for row in finished:
        item = activity.setdefault(row["conversation_id"], idle_activity())
        item["last_finished_run_id"] = row["run_id"]
        item["last_finished_state"] = row["state"]
        item["last_finished_at"] = json.loads(row["payload_json"]).get("finished_at")
        item["next_vector_ready"] = bool(row["has_vector"]) and row["state"] == "COMPLETED" and item["state"] == "IDLE"
    return activity


# --- submission, queue and dispatch -----------------------------------------------


def _parse_prompt(prompt: str) -> tuple[list[dict[str, Any]], str, list[str]]:
    commands: list[dict[str, Any]] = []
    unknown: list[str] = []
    question_lines: list[str] = []
    for line in prompt.splitlines():
        stripped = line.strip()
        if stripped.startswith("/") and not stripped.startswith("//"):
            name, _, rest = stripped.partition(" ")
            spec = COMMANDS.get(name.lower())
            if spec is None:
                skill = resolve_skill(name, list_skills()["skills"])
                if skill is None:
                    unknown.append(name)
                    continue
                skill_arguments, problem = _skill_arguments(rest.strip())
                if problem:
                    unknown.append(f"{name} ({problem})")
                    continue
                commands.append({"command": name.lower(), "tool": "skill.run",
                                 "arguments": {"skill_id": skill["skill_id"], "arguments": skill_arguments}})
                continue
            arguments: dict[str, Any] = dict(spec.get("extra", {}))
            if spec["arg"]:
                if not rest.strip():
                    unknown.append(f"{name} (missing {spec['arg']})")
                    continue
                arguments[spec["arg"]] = rest.strip()
            commands.append({"command": name.lower(), "tool": spec["tool"], "arguments": arguments})
        else:
            question_lines.append(line)
    return commands, "\n".join(question_lines).strip(), unknown


def _skill_arguments(rest: str) -> tuple[dict[str, Any], str | None]:
    """``/skill {"key": "value"}`` passes a JSON object; ``/skill some text`` passes {"input": "some text"}."""
    if not rest:
        return {}, None
    if rest.startswith("{"):
        try:
            value = json.loads(rest)
        except json.JSONDecodeError:
            return {}, "arguments are not valid JSON"
        if not isinstance(value, dict):
            return {}, "arguments must be a JSON object"
        return value, None
    return {"input": rest}, None


def _plugin_contexts(question: str, cfg: Settings) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Resolve @plugin mentions to their staged reference text; unknown or unreadable ones become warnings."""
    contexts: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    for plugin_id in find_mentions(question):
        try:
            contexts.append(read_plugin_text(plugin_id, cfg))
        except PluginIntakeError as exc:
            if exc.status == "ERROR_PLUGIN_NOT_FOUND":
                # "@word.word" that names no plugin is ordinary text; say so once, quietly.
                warnings.append({"status": "WARN_UNKNOWN_PLUGIN", "category": "INPUT_INVALID", "detail": f"@{plugin_id}"})
            else:
                warnings.append({"status": exc.status, "category": classify_error(exc.status), "detail": f"@{plugin_id}"})
    return contexts, warnings


def chat_palette(cfg: Settings = settings) -> dict[str, Any]:
    """Everything the composer can suggest: directives, /commands, /skills and @plugins."""
    commands = available_modes()["commands"]
    skills = [
        {"command": "/" + skill["skill_id"].rsplit("/", 1)[-1], "skill_id": skill["skill_id"], "description": skill["description"],
         "runtime": skill["runtime"]}
        for skill in list_skills()["skills"]
    ]
    try:
        plugins = [
            {"mention": "@" + row["plugin_id"], "plugin_id": row["plugin_id"], "version": row["version"],
             "name": row.get("name"), "description": row.get("description"), "integrity": row.get("integrity")}
            for row in list_plugins(cfg)["plugins"]
        ]
    except PluginIntakeError:
        plugins = []
    return {"status": "CHAT_PALETTE_OK", "directives": directive_vocabulary(), "commands": commands, "skills": skills, "plugins": plugins}


def submit_message(
    conversation_id: str,
    prompt: str,
    *,
    mode: str = "ask",
    options: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
    interrupt: bool = False,
    dismiss_pending_question: bool = False,
    require_idle: bool = False,
    attachment_ids: list[str] | None = None,
    retry_of: str | None = None,
    cfg: Settings = settings,
) -> dict[str, Any]:
    ensure_db(cfg.sqlite_path)
    text = (prompt or "").strip()
    if not text:
        raise RunError("ERROR_RUN_PROMPT_EMPTY", "Message text is required.")
    if len(text) > MAX_PROMPT_CHARS:
        raise RunError("ERROR_RUN_PROMPT_TOO_LONG", f"Message exceeds {MAX_PROMPT_CHARS} characters.")
    if mode not in MODES:
        raise RunError("ERROR_RUN_MODE_INVALID", f"Mode must be one of {sorted(MODES)}.")
    if get_conversation(conversation_id, cfg) is None:
        raise RunError("ERROR_CONVERSATION_NOT_FOUND", conversation_id)
    wanted = list(dict.fromkeys(attachment_ids or []))
    if len(wanted) > MAX_ATTACHMENTS_PER_MESSAGE:
        raise RunError("ERROR_ATTACHMENT_LIMIT", f"A message can carry up to {MAX_ATTACHMENTS_PER_MESSAGE} files.")
    carried: list[dict[str, Any]] = []
    for attachment_id in wanted:
        # Only files uploaded to this conversation can be attached; an id from another chat is not found.
        try:
            meta = get_attachment(conversation_id, str(attachment_id), cfg)
        except (AttachmentError, OSError, ValueError) as exc:
            raise RunError("ERROR_ATTACHMENT_NOT_FOUND", f"Attachment not found: {attachment_id}") from exc
        carried.append({key: meta[key] for key in ("attachment_id", "name", "kind", "media_type", "bytes")})
    if dismiss_pending_question:
        pending = get_pending_interaction(conversation_id, cfg)
        if pending is not None:
            dismiss_interaction(pending["interaction_id"], expected_version=pending["version"], reason="NEW_MESSAGE_SUPERSEDES", dismissed_by="user", cfg=cfg)
            waiting_run = run_for_interaction(pending["interaction_id"], cfg)
            if waiting_run:
                resume_waiting_run(waiting_run, cfg)
    now = utc_now()
    with _Tx(cfg) as conn:
        if idempotency_key:
            row = conn.execute(
                "SELECT * FROM work_runs WHERE conversation_id = ? AND idempotency_key = ?", (conversation_id, idempotency_key)
            ).fetchone()
            if row is not None:
                existing = _row_to_run(row)
                return {"status": "RUN_DUPLICATE_RETURNED", "run": existing}
        if require_idle:
            active = conn.execute(
                "SELECT run_id FROM work_runs WHERE conversation_id = ? "
                "AND state IN ('QUEUED','RUNNING','AWAITING_APPROVAL','AWAITING_INPUT','PAUSED') LIMIT 1",
                (conversation_id,),
            ).fetchone()
            if active is not None:
                raise RunError("ERROR_RUN_CONFLICTING_ACTIVE", str(active["run_id"]))
        seq_row = conn.execute("SELECT COALESCE(MAX(queue_seq), 0) AS seq FROM work_runs").fetchone()
        queue_seq = int(seq_row["seq"]) + 1
        run_id = stable_id("wrun", conversation_id, text, now, str(queue_seq))
        body: dict[str, Any] = {
            "run_id": run_id,
            "conversation_id": conversation_id,
            "prompt": text,
            "mode": mode,
            "options": dict(options or {}),
            "idempotency_key": idempotency_key,
            "created_at": now,
            "phase": "start",
            "tool_call_ids": [],
            "reported_call_ids": [],
            "approval_requested_ids": [],
            "round": 1,
            "cancel_requested": False,
        }
        if carried:
            body["attachments"] = carried
        if retry_of:
            body["retry_of"] = retry_of
        body["run_manifest"] = _project_run_manifest({**body, "state": "QUEUED"})
        conn.execute(
            "INSERT INTO work_runs (run_id, conversation_id, queue_seq, state, idempotency_key, version, payload_json) VALUES (?, ?, ?, 'QUEUED', ?, 1, ?)",
            (run_id, conversation_id, queue_seq, idempotency_key, json.dumps(body, ensure_ascii=False, sort_keys=True)),
        )
        position = conn.execute(
            "SELECT COUNT(*) AS n FROM work_runs WHERE conversation_id = ? AND state IN ('QUEUED','RUNNING','AWAITING_APPROVAL','AWAITING_INPUT','PAUSED') AND queue_seq < ?",
            (conversation_id, queue_seq),
        ).fetchone()["n"]
        _emit(conn, run_id, "queued", {"mode": mode, "ahead": int(position), **({"retry_of": retry_of} if retry_of else {})})
        if interrupt:
            active = conn.execute(
                "SELECT * FROM work_runs WHERE conversation_id = ? AND state IN ('RUNNING','AWAITING_APPROVAL','AWAITING_INPUT','PAUSED')",
                (conversation_id,),
            ).fetchall()
            interrupt_ids = [row["run_id"] for row in active]
        else:
            interrupt_ids = []
    for active_id in interrupt_ids:
        stop_run(active_id, reason="SUPERSEDED_BY_NEW_MESSAGE", cfg=cfg)
    _dispatch(conversation_id, cfg)
    return {"status": "RUN_SUBMITTED", "run": get_run(run_id, cfg), "ahead": int(position)}


def _dispatch(conversation_id: str, cfg: Settings) -> str | None:
    """Claim the oldest queued run when the conversation has no active run (exactly-once)."""
    with _CONVERSATION_DISPATCH_LOCK, _Tx(cfg) as conn:
        active = conn.execute(
            "SELECT 1 FROM work_runs WHERE conversation_id = ? AND state IN ('RUNNING','AWAITING_APPROVAL','AWAITING_INPUT','PAUSED') LIMIT 1",
            (conversation_id,),
        ).fetchone()
        if active is not None:
            return None
        row = conn.execute(
            "SELECT * FROM work_runs WHERE conversation_id = ? AND state = 'QUEUED' ORDER BY queue_seq ASC LIMIT 1",
            (conversation_id,),
        ).fetchone()
        if row is None:
            return None
        run = _row_to_run(row)
        run["state"] = "RUNNING"
        run["started_at"] = utc_now()
        _save(conn, run)
    _schedule(run["run_id"], cfg)
    return run["run_id"]


def _schedule(run_id: str, cfg: Settings) -> None:
    if _EXECUTION_MODE["mode"] == "inline":
        advance_run(run_id, cfg)
        return
    threading.Thread(target=advance_run, args=(run_id, cfg), name=f"run-{run_id}", daemon=True).start()


def edit_queued_run(run_id: str, prompt: str, *, expected_version: int, cfg: Settings = settings) -> dict[str, Any]:
    text = (prompt or "").strip()
    if not text:
        raise RunError("ERROR_RUN_PROMPT_EMPTY", "Message text is required.")
    with _Tx(cfg) as conn:
        run = _load(conn, run_id)
        if run["state"] != "QUEUED":
            raise RunError("ERROR_RUN_NOT_QUEUED", f"Only queued messages can be edited; run is {run['state']}.")
        if run["version"] != expected_version:
            raise RunError("ERROR_RUN_VERSION_CONFLICT", "The message changed since it was loaded.")
        run["prompt"] = text
        run["edited_at"] = utc_now()
        _save(conn, run)
    return get_run(run_id, cfg)


def stop_run(run_id: str, *, reason: str = "USER_STOP", cfg: Settings = settings) -> dict[str, Any]:
    """Cancel a queued run, or interrupt an active one before its next step (F03)."""
    ensure_db(cfg.sqlite_path)
    with _Tx(cfg) as conn:
        run = _load(conn, run_id)
        state = run["state"]
        if state in TERMINAL_STATES:
            raise RunError("ERROR_RUN_ALREADY_FINISHED", f"Run is {state}.")
        cancelled_before_start = state == "QUEUED"
        if cancelled_before_start:
            run["state"] = "CANCELLED"
            run["finished_at"] = utc_now()
            run["outcome"] = "CANCELLED_BEFORE_START"
            _save(conn, run)
            _emit(conn, run_id, "cancelled", {"reason": reason})
    if cancelled_before_start:
        return get_run(run_id, cfg)
    with _Tx(cfg) as conn:
        run = _load(conn, run_id)
        state = run["state"]
        if state in TERMINAL_STATES:
            raise RunError("ERROR_RUN_ALREADY_FINISHED", f"Run is {state}.")
        run["cancel_requested"] = True
        run["cancel_reason"] = reason
        run["stop_requested_at"] = utc_now()
        # Record what was executing when stop was pressed: its side effects may still land (F03).
        run["in_flight_at_stop"] = [call["tool_call_id"] for call in _run_calls(run, cfg) if call["status"] == "RUNNING"]
        _save(conn, run)
        waiting = state in WAITING_STATES or state == "PAUSED"
    if waiting:
        # Nothing is executing; finalize now under the run lock.
        _with_run_lock(run_id, lambda: _finalize_interrupt(run_id, cfg))
        _dispatch(run["conversation_id"], cfg)
    return get_run(run_id, cfg)


def pause_run(run_id: str, cfg: Settings = settings) -> dict[str, Any]:
    """Hold a started run. A run waiting on the person pauses at once; a working run pauses after its current
    step, so an action that is already executing is never cut off. Nothing is approved or cancelled by pausing."""
    ensure_db(cfg.sqlite_path)
    with _Tx(cfg) as conn:
        run = _load(conn, run_id)
        state = run["state"]
        if state in TERMINAL_STATES:
            raise RunError("ERROR_RUN_ALREADY_FINISHED", f"Run is {state}.")
        if state == "QUEUED":
            raise RunError("ERROR_RUN_NOT_STARTED", "A queued message has not started; edit or cancel it instead.")
        if run.get("cancel_requested"):
            raise RunError("ERROR_RUN_STOPPING", "The run is already being stopped.")
        if state in WAITING_STATES:
            _enter_paused(conn, run)
        elif state == "RUNNING" and not run.get("pause_requested"):
            run["pause_requested"] = True
            run["pause_requested_at"] = utc_now()
            _save(conn, run)
    return get_run(run_id, cfg)


def _enter_paused(conn: Any, run: dict[str, Any]) -> None:
    run["paused_from"] = run["state"]
    run["state"] = "PAUSED"
    run["paused_at"] = utc_now()
    run["pause_requested"] = False
    _save(conn, run)
    _emit(conn, run["run_id"], "paused", {"from": run["paused_from"]})


def _apply_pause(run_id: str, cfg: Settings) -> bool:
    """Carry out a requested pause between steps. True when the run is paused and must not be advanced."""
    with _Tx(cfg) as conn:
        run = _load(conn, run_id)
        if run["state"] == "PAUSED":
            return True
        if not run.get("pause_requested") or run.get("cancel_requested"):
            return False
        if run["state"] in TERMINAL_STATES or run["state"] == "QUEUED":
            return False
        _enter_paused(conn, run)
        return True


def resume_run(run_id: str, cfg: Settings = settings) -> dict[str, Any]:
    """Continue a paused run from the state it was paused in. A pause not yet carried out is withdrawn."""
    ensure_db(cfg.sqlite_path)
    with _Tx(cfg) as conn:
        run = _load(conn, run_id)
        if run["state"] == "RUNNING" and run.get("pause_requested"):
            run["pause_requested"] = False
            _save(conn, run)
            return run
        if run["state"] != "PAUSED":
            raise RunError("ERROR_RUN_NOT_PAUSED", f"Only a paused run can be resumed; run is {run['state']}.")
        restored = run.pop("paused_from", None) or "RUNNING"
        run["state"] = restored
        run["pause_requested"] = False
        run["resumed_at"] = utc_now()
        _save(conn, run)
        _emit(conn, run_id, "resumed", {"to": restored})
    # A decision made while the run was paused (an approval, an answer) is picked up by this pass.
    _schedule(run_id, cfg)
    return get_run(run_id, cfg)


def retry_run(run_id: str, cfg: Settings = settings) -> dict[str, Any]:
    """Send a failed, stopped or cancelled run's message again as a new run in the same chat.

    Nothing from the earlier run is replayed: every action is proposed and approved afresh. Asking twice for
    the same run returns the first retry instead of starting a second one."""
    run = get_run(run_id, cfg)
    if run["state"] not in RETRYABLE_STATES:
        raise RunError("ERROR_RUN_NOT_RETRYABLE", f"Only a failed, stopped or cancelled run can be retried; run is {run['state']}.")
    return submit_message(
        run["conversation_id"],
        run.get("prompt") or "",
        mode=run.get("mode") or "ask",
        options=dict(run.get("options") or {}),
        idempotency_key=f"retry:{run_id}",
        attachment_ids=[item["attachment_id"] for item in run.get("attachments") or []],
        retry_of=run_id,
        cfg=cfg,
    )


def _finalize_interrupt(run_id: str, cfg: Settings) -> None:
    calls = _run_calls(get_run(run_id, cfg), cfg)
    cancelled = []
    for call in calls:
        if call["status"] in {"PENDING_APPROVAL", "APPROVED"}:
            try:
                cancel_tool_call(call["tool_call_id"], cfg=cfg, cancelled_by="system", reason="run stopped")
                cancelled.append(call["tool_call_id"])
            except ToolRuntimeError:
                pass
    in_flight = [call["tool_call_id"] for call in calls if call["status"] == "RUNNING"]
    with _Tx(cfg) as conn:
        run = _load(conn, run_id)
        if run["state"] in TERMINAL_STATES:
            return
        pending_id = run.get("pending_interaction_id")
        run["state"] = "INTERRUPTED"
        run["finished_at"] = utc_now()
        run["outcome"] = run.get("cancel_reason") or "USER_STOP"
        stopped = [child for child in (run.get("agent") or {}).get("children") or [] if child.get("status") == "RUNNING"]
        for child in stopped:
            child["status"] = "INTERRUPTED"
        _save(conn, run)
        for child in stopped:
            _emit(conn, run_id, "subagent", {"child_id": child["child_id"], "n": child["n"], "status": "INTERRUPTED",
                                             "steps": child.get("step", 0), "tool_call_ids": list(child.get("proposed_call_ids") or [])})
        _emit(conn, run_id, "interrupted", {
            "reason": run["outcome"],
            "cancelled_tool_call_ids": cancelled,
            "in_flight_at_stop": run.get("in_flight_at_stop", []),
            "still_running_tool_call_ids": in_flight,
        })
    if pending_id:
        interaction = get_interaction(pending_id, cfg)
        if interaction and interaction["status"] == "PENDING":
            try:
                dismiss_interaction(pending_id, expected_version=interaction["version"], reason="RUN_STOPPED", dismissed_by="system", cfg=cfg)
            except InteractionError:
                pass


def reconcile_runs_on_startup(cfg: Settings = settings) -> dict[str, Any]:
    """A RUNNING run at startup lost its executor: record INTERRUPTED; waiting and paused runs stay resumable."""
    ensure_db(cfg.sqlite_path)
    with _Tx(cfg) as conn:
        rows = conn.execute("SELECT * FROM work_runs WHERE state = 'RUNNING'").fetchall()
        interrupted = []
        for row in rows:
            run = _row_to_run(row)
            run["state"] = "INTERRUPTED"
            run["finished_at"] = utc_now()
            run["outcome"] = "PROCESS_RESTART"
            _save(conn, run)
            _emit(conn, run["run_id"], "interrupted", {"reason": "PROCESS_RESTART"})
            interrupted.append(run["run_id"])
        conversations = [row["conversation_id"] for row in conn.execute("SELECT DISTINCT conversation_id FROM work_runs WHERE state = 'QUEUED'").fetchall()]
    for conversation_id in conversations:
        _dispatch(conversation_id, cfg)
    return {"status": "RUN_RECONCILE_OK", "interrupted": interrupted}


def resume_waiting_run(run_id: str, cfg: Settings = settings) -> None:
    """Called after a tool decision or question answer; advances the run if it can proceed."""
    run = get_run(run_id, cfg)
    if run["state"] in {"AWAITING_APPROVAL", "AWAITING_INPUT"}:
        _schedule(run_id, cfg)


def run_for_interaction(interaction_id: str, cfg: Settings = settings) -> str | None:
    ensure_db(cfg.sqlite_path)
    with get_connection(cfg.sqlite_path) as conn:
        rows = conn.execute("SELECT * FROM work_runs WHERE state = 'AWAITING_INPUT'").fetchall()
    for row in rows:
        if _row_to_run(row).get("pending_interaction_id") == interaction_id:
            return row["run_id"]
    return None


# --- step execution ---------------------------------------------------------------


def _with_run_lock(run_id: str, fn: Any) -> Any:
    with _LOCKS_GUARD:
        lock = _RUN_LOCKS.setdefault(run_id, threading.Lock())
    with lock:
        return fn()


def advance_run(run_id: str, cfg: Settings = settings) -> None:
    """Advance a run as far as it can go; exactly one advancer per run at a time."""
    with _LOCKS_GUARD:
        lock = _RUN_LOCKS.setdefault(run_id, threading.Lock())
    if not lock.acquire(blocking=False):
        with _LOCKS_GUARD:
            _RUN_KICKS.add(run_id)
        return
    try:
        while True:
            with _LOCKS_GUARD:
                _RUN_KICKS.discard(run_id)
            try:
                _advance_once(run_id, cfg)
            except Exception as exc:  # noqa: BLE001 - a crash must end the run FAILED, never silently RUNNING
                _fail(run_id, "ERROR_RUN_INTERNAL_FAILURE", f"{type(exc).__name__}: {exc}", cfg)
            with _LOCKS_GUARD:
                again = run_id in _RUN_KICKS
            if not again:
                break
        # A step that ended waiting on the person returns without reaching the between-step check.
        _apply_pause(run_id, cfg)
    finally:
        lock.release()
    run = get_run(run_id, cfg)
    if run["state"] in TERMINAL_STATES:
        _dispatch(run["conversation_id"], cfg)


# Plain-language detail for statuses that arrive without one; never the status code repeated.
STATUS_DETAILS = {
    "ERROR_NO_SOURCES": "No sources have been added to this workspace yet.",
    "ERROR_NO_RETRIEVAL_CONTEXT": "No local source matches this question.",
    "ERROR_ANSWER_UNAVAILABLE": "The answer step returned nothing.",
}


def _fail(run_id: str, status: str, detail: str, cfg: Settings) -> None:
    with _Tx(cfg) as conn:
        run = _load(conn, run_id)
        if run["state"] in TERMINAL_STATES:
            return
        run["state"] = "FAILED"
        run["finished_at"] = utc_now()
        run["error"] = {"status": status, "category": classify_error(status), "detail": detail}
        run["outcome"] = "FAILED"
        _save(conn, run)
        _emit(conn, run_id, "error", run["error"])
        _emit(conn, run_id, "final", {"outcome": "FAILED", "error": run["error"]})


def _update(run_id: str, cfg: Settings, change: Any, events: list[tuple[str, dict[str, Any]]] | None = None) -> dict[str, Any]:
    with _Tx(cfg) as conn:
        run = _load(conn, run_id)
        change(run)
        _save(conn, run)
        for event_type, data in events or []:
            _emit(conn, run_id, event_type, data)
    return run


def _emit_only(run_id: str, cfg: Settings, event_type: str, data: dict[str, Any]) -> None:
    with _Tx(cfg) as conn:
        _emit(conn, run_id, event_type, data)


def _cancel_checkpoint(run_id: str, cfg: Settings) -> bool:
    run = get_run(run_id, cfg)
    if run.get("cancel_requested") and run["state"] not in TERMINAL_STATES:
        _finalize_interrupt(run_id, cfg)
        return True
    return run["state"] in TERMINAL_STATES


def _advance_once(run_id: str, cfg: Settings) -> None:
    for _ in range(64):  # bounded phase transitions per advance
        if _cancel_checkpoint(run_id, cfg) or _apply_pause(run_id, cfg):
            return
        run = get_run(run_id, cfg)
        phase = run["phase"]
        if phase == "start":
            _phase_start(run, cfg)
        elif phase == "tools":
            if not _phase_tools(run, cfg):
                return
        elif phase == "tools_decision":
            if not _phase_tools_decision(run, cfg):
                return
        elif phase == "agent":
            if not _phase_agent(run, cfg):
                return
        elif phase == "subagent":
            if not _phase_subagent(run, cfg):
                return
        elif phase == "answer":
            _phase_answer(run, cfg)
        elif phase == "done":
            return
        else:
            raise RunError("ERROR_RUN_PHASE_UNKNOWN", phase)
    # Budget used up mid-run (a long agent or subagent run): continue in a fresh pass rather than stall.
    # Every phase still moves toward an end; the agent and subagent step limits bound the total work.
    with _LOCKS_GUARD:
        _RUN_KICKS.add(run_id)


def _phase_start(run: dict[str, Any], cfg: Settings) -> None:
    run_id = run["run_id"]
    # An ALL-CAPS first or last line (PLAN, RUN AUTO, PLAN MAX…) chooses this message's mode and effort.
    directive, prompt, directive_warnings = extract_directive(run["prompt"])
    if directive is not None:
        mode, adopted = apply_directive(directive, run["mode"], run.get("options", {}))

        def adopt(current: dict[str, Any]) -> None:
            current["requested_mode"] = current["mode"]
            current["mode"] = mode
            current["options"] = adopted
            current["directive"] = directive

        _update(run_id, cfg, adopt)
        run = {**run, "requested_mode": run["mode"], "mode": mode, "options": adopted, "directive": directive}
    options = run.get("options", {})
    commands, question, unknown = _parse_prompt(prompt)
    if directive is not None and not question and not commands:
        question = DIRECTIVE_ONLY_QUESTIONS[run["mode"]]
    plugin_contexts, plugin_warnings = _plugin_contexts(question, cfg) if question else ([], [])
    started = {"mode": run["mode"], "prompt": run["prompt"], "attachments": run.get("attachments") or []}
    if directive is not None:
        started["directive"] = directive
    _emit_only(run_id, cfg, "run_started", started)
    try:
        route = plan_model_route(
            task_type="cited_qa",
            preferred_provider=options.get("model_provider"),
            preferred_model=options.get("model_name"),
            allow_live=bool(options.get("allow_live")),
            require_offline=bool(options.get("require_offline")),
            system_offline=bool(options.get("system_offline")),
            cfg=cfg,
        )
        route_event = {
            "status": route["status"],
            "selected_provider": route["selected_provider"],
            "selected_model": route["selected_model"],
            "selection_reason": route["selection_reason"],
            "route_sha256": route["route_sha256"],
            "candidates": [{"provider": row["provider"], "eligible": row["eligible"], "reasons": row["reasons"],
                            "warnings": row.get("warnings", [])} for row in route["candidates"]],
        }
        if route["status"] != "MODEL_ROUTE_READY":
            route_event["detail"] = describe_blocked_route(route, route["constraints"].get("preferred_provider"), cfg)
    except (ModelRoutingError, ModelProviderError) as exc:
        route_event = {"status": "MODEL_ROUTE_BLOCKED", "error": getattr(exc, "status", type(exc).__name__)}
    _emit_only(run_id, cfg, "route", route_event)
    for item in directive_warnings:
        _emit_only(run_id, cfg, "warning", {**item, "category": "INPUT_INVALID"})
    for name in unknown:
        _emit_only(run_id, cfg, "warning", {"status": "WARN_UNKNOWN_COMMAND", "category": "INPUT_INVALID", "detail": name})
    for item in plugin_warnings:
        _emit_only(run_id, cfg, "warning", item)
    steps = [
        {"step": f"{command['command']} -> {command['tool']}", "tool": command["tool"], "arguments": command["arguments"],
         "requires_approval": not (run["mode"] == "auto" and _auto_approvable(command["tool"]))}
        for command in commands
    ]
    if question:
        steps += [{"step": f"attach @{item['plugin_id']} {item['version']} reference"} for item in plugin_contexts]
        steps += [{"step": "retrieve local sources"}]
        if _agent_enabled(run, question):
            steps += [{"step": "the model may propose actions; each one asks first unless it is local and read-only in Auto"}]
        steps += [{"step": "compose a cited answer"}]
    _emit_only(run_id, cfg, "plan", {"goal": question or "Run the requested actions.", "mode": run["mode"], "steps": steps})

    if run["mode"] == "plan":
        summary = "Plan only; nothing was executed. Steps: " + "; ".join(step["step"] for step in steps) if steps else "Plan only; nothing to do."
        _complete(run_id, cfg, outcome="PLAN_ONLY", assistant_text=summary)
        return

    call_ids = []
    events: list[tuple[str, dict[str, Any]]] = []
    for command in commands:
        try:
            call = request_tool_call(command["tool"], command["arguments"], cfg=cfg, requested_by="user", reason=command["command"], run_id=run_id)["tool_call"]
        except ToolRuntimeError as exc:
            events.append(("warning", {"status": exc.status, "category": classify_error(exc.status), "detail": exc.detail}))
            continue
        if run["mode"] == "auto" and _auto_approvable(call["tool_name"]):
            call = approve_tool_call(call["tool_call_id"], cfg=cfg, approved_by="policy:auto-local-read-only", expected_arguments_sha256=call["arguments_sha256"])["tool_call"]
        call_ids.append(call["tool_call_id"])
        events.append(("tool_call", _call_view(call)))

    block = plugin_context_block(plugin_contexts)
    if block:
        question = f"{question}\n\n{block}"
        current_plugins = [{"plugin_id": item["plugin_id"], "version": item["version"]} for item in plugin_contexts]
    else:
        current_plugins = []

    def change(current: dict[str, Any]) -> None:
        current["tool_call_ids"] = call_ids
        current["question"] = question
        if current_plugins:
            current["plugins"] = current_plugins
        current["phase"] = "tools" if call_ids else ("agent" if _agent_enabled(current, question) else "answer")

    _update(run_id, cfg, change, events)


def _subagent_labels(run: dict[str, Any]) -> dict[str, int]:
    """Which subagent (by number) proposed each call, so its cards say so."""
    return {call_id: int(child["n"]) for child in (run.get("agent") or {}).get("children") or []
            for call_id in child.get("proposed_call_ids") or []}


def _call_view(call: dict[str, Any], subagent: int | None = None) -> dict[str, Any]:
    view = {
        "tool_call_id": call["tool_call_id"],
        "tool_name": call["tool_name"],
        "arguments": call.get("arguments", {}),
        "arguments_sha256": call.get("arguments_sha256"),
        "status": call["status"],
        "retry_of": call.get("retry_of"),
        # "model" when the chat's model proposed the call; the person still decides.
        "requested_by": call.get("requested_by"),
    }
    if subagent is not None:
        view["subagent"] = subagent  # a subagent proposed it; the person still decides
    return view


def _result_view(call: dict[str, Any], subagent: int | None = None) -> dict[str, Any]:
    result = call.get("result") or {}
    status = call["status"]
    view = {**_call_view(call, subagent), "result_status": result.get("status")}
    if status in {"FAILED", "INTERRUPTED"}:
        view["error"] = {"status": result.get("status"), "category": classify_error(result.get("status")), "detail": result.get("detail")}
    elif status in {"DENIED", "CANCELLED"}:
        view["error"] = {"status": f"TOOL_CALL_{status}", "category": "BLOCKED_ACTION", "detail": None}
    else:
        view["result"] = _compact(result)
    return view


def _compact(value: Any, depth: int = 0) -> Any:
    """Bound result payloads in events; the full result stays on the tool call record."""
    if depth > 3:
        return "…"
    if isinstance(value, dict):
        return {key: _compact(item, depth + 1) for key, item in list(value.items())[:40]}
    if isinstance(value, list):
        return [_compact(item, depth + 1) for item in value[:20]]
    if isinstance(value, str) and len(value) > 2000:
        return value[:2000] + "…"
    return value


def _phase_tools(run: dict[str, Any], cfg: Settings) -> bool:
    run_id = run["run_id"]
    calls = _run_calls(run, cfg)
    labels = _subagent_labels(run)
    pending = [call for call in calls if call["status"] == "PENDING_APPROVAL"]
    if pending:
        new_requests = [call for call in pending if call["tool_call_id"] not in run["approval_requested_ids"]]

        def change(current: dict[str, Any]) -> None:
            current["state"] = "AWAITING_APPROVAL"
            current["approval_requested_ids"] = sorted(set(current["approval_requested_ids"]) | {call["tool_call_id"] for call in new_requests})

        _update(run_id, cfg, change, [("approval_request", _call_view(call, labels.get(call["tool_call_id"]))) for call in new_requests])
        return False
    if run["state"] != "RUNNING":
        _update(run_id, cfg, lambda current: current.__setitem__("state", "RUNNING"))
    for call in calls:
        if call["status"] != "APPROVED":
            continue
        # Between actions: a stop or a pause takes effect before the next one starts, never during one.
        if _cancel_checkpoint(run_id, cfg) or _apply_pause(run_id, cfg):
            return False
        _emit_only(run_id, cfg, "tool_started", _call_view(call, labels.get(call["tool_call_id"])))
        try:
            run_tool_call(call["tool_call_id"], cfg=cfg, executed_by=f"run:{run_id}")
        except ToolRuntimeError:
            pass  # the failure is recorded on the call; reported below from the record
    calls = _run_calls(get_run(run_id, cfg), cfg)
    reported = set(get_run(run_id, cfg)["reported_call_ids"])
    terminal = [call for call in calls if call["status"] in {"EXECUTED", "FAILED", "DENIED", "CANCELLED", "INTERRUPTED"}]
    unreported = [call for call in terminal if call["tool_call_id"] not in reported]
    if len(terminal) != len(calls):
        return False  # something is still running elsewhere; a later kick resumes
    round_ids = set(get_run(run_id, cfg).get("round_call_ids") or [call["tool_call_id"] for call in calls])
    round_calls = [call for call in calls if call["tool_call_id"] in round_ids]
    failed = [call for call in round_calls if call["status"] in {"FAILED", "INTERRUPTED"}]
    if run.get("agent_round"):
        failed = []  # a failed action the model proposed goes back to the model, not to a question
    events = [("tool_result", _result_view(call, labels.get(call["tool_call_id"]))) for call in unreported]
    events.append(("tool_summary", {"round": run["round"], **summarize_tool_calls(calls)}))

    def record_round(current: dict[str, Any]) -> None:
        current["reported_call_ids"] = sorted(set(current["reported_call_ids"]) | {call["tool_call_id"] for call in unreported})
        current["phase"] = "tools_decision" if failed else ("agent" if _agent_enabled(current) else "answer")
        current["failed_call_ids"] = [call["tool_call_id"] for call in failed]

    _update(run_id, cfg, record_round, events)
    if failed:
        _ask_about_failures(get_run(run_id, cfg), failed, len(round_calls), cfg)
        return False
    return True


def _ask_about_failures(run: dict[str, Any], failed: list[dict[str, Any]], total: int, cfg: Settings) -> None:
    names = ", ".join(sorted({call["tool_name"] for call in failed}))
    interaction = create_interaction(
        run["conversation_id"],
        question=f"{len(failed)} of {total} actions failed ({names}). How should Mucaro continue?",
        options=[
            {"option_id": "retry_failed", "label": "Retry the failed action" + ("s" if len(failed) > 1 else ""),
             "consequence": "Requests only the failed action(s) again; each needs a fresh approval. Successful actions are not repeated."},
            {"option_id": "continue", "label": "Continue without them", "consequence": "Uses only the results that succeeded."},
            {"option_id": "stop", "label": "Stop here", "consequence": "Ends this run; nothing else is executed."},
        ],
        allow_freeform=True,
        dismiss_pending=True,
        created_by="run",
        cfg=cfg,
    )

    def change(current: dict[str, Any]) -> None:
        current["state"] = "AWAITING_INPUT"
        current["pending_interaction_id"] = interaction["interaction_id"]

    _update(run["run_id"], cfg, change, [("question", {"interaction_id": interaction["interaction_id"], "version": interaction["version"],
                                                       "question": interaction["question"], "options": interaction["options"],
                                                       "allow_freeform": interaction["allow_freeform"]})])


def _phase_tools_decision(run: dict[str, Any], cfg: Settings) -> bool:
    run_id = run["run_id"]
    interaction = get_interaction(run.get("pending_interaction_id") or "", cfg)
    if interaction is None or interaction["status"] == "PENDING":
        if run["state"] != "AWAITING_INPUT":
            _update(run_id, cfg, lambda current: current.__setitem__("state", "AWAITING_INPUT"))
        return False
    resolution = interaction.get("resolution") or {}
    choice = resolution.get("option_id")
    resolved_event = {"interaction_id": interaction["interaction_id"], "status": interaction["status"], "option_id": choice,
                      "freeform_text": resolution.get("freeform_text")}
    if interaction["status"] == "DISMISSED":
        _emit_only(run_id, cfg, "question_resolved", resolved_event)
        _complete(run_id, cfg, outcome="QUESTION_DISMISSED", assistant_text="Stopped: the question was dismissed, so no further actions ran.")
        return False
    if choice == "stop":
        _emit_only(run_id, cfg, "question_resolved", resolved_event)
        _complete(run_id, cfg, outcome="STOPPED_BY_USER_CHOICE", assistant_text="Stopped at your request; no further actions ran.")
        return False
    if choice == "retry_failed":
        failed = [call for call in _run_calls(run, cfg) if call["tool_call_id"] in set(run.get("failed_call_ids", []))]
        new_ids, events = [], [("question_resolved", resolved_event)]
        for call in failed:
            retry = request_tool_call(call["tool_name"], dict(call.get("arguments") or {}), cfg=cfg, requested_by="user",
                                      reason=f"retry of {call['tool_call_id']}", run_id=run_id, retry_of=call["tool_call_id"])["tool_call"]
            if run["mode"] == "auto" and _auto_approvable(retry["tool_name"]):
                retry = approve_tool_call(retry["tool_call_id"], cfg=cfg, approved_by="policy:auto-local-read-only", expected_arguments_sha256=retry["arguments_sha256"])["tool_call"]
            new_ids.append(retry["tool_call_id"])
            events.append(("retry_requested", _call_view(retry)))

        def change(current: dict[str, Any]) -> None:
            current["tool_call_ids"] = current["tool_call_ids"] + new_ids
            current["round_call_ids"] = new_ids
            current["round"] = current["round"] + 1
            current["pending_interaction_id"] = None
            current["state"] = "RUNNING"
            current["phase"] = "tools"

        _update(run_id, cfg, change, events)
        return True
    events = [("question_resolved", resolved_event)]
    if resolution.get("freeform_text"):
        events.append(("user_note", {"text": resolution["freeform_text"]}))

    def proceed(current: dict[str, Any]) -> None:
        current["pending_interaction_id"] = None
        current["state"] = "RUNNING"
        current["phase"] = "agent" if _agent_enabled(current) else "answer"

    _update(run_id, cfg, proceed, events)
    return True


def _bind_cloned_repository(run: dict[str, Any], call: dict[str, Any], cfg: Settings) -> None:
    """An approved clone the model proposed binds the chat to that repository, as its approval card said.

    Only when the chat has no repository yet: a clone never replaces a binding the person chose.
    """
    result = call.get("result") or {}
    if call.get("tool_name") != "repo.clone" or call.get("status") != "EXECUTED" or result.get("status") != "CODING_CLONE_OK":
        return
    conversation = get_conversation(run["conversation_id"], cfg) or {}
    if conversation.get("repo"):
        return
    set_conversation_repo(run["conversation_id"], {"repo_root": result["repo_root"], "remote_repo": result.get("remote_repo")}, cfg)
    _emit_only(run["run_id"], cfg, "warning", {"status": "NOTE_CHAT_BOUND_TO_CLONED_REPOSITORY", "detail": str(result["repo_root"])})


def _run_attachments(run: dict[str, Any], cfg: Settings) -> dict[str, Any] | None:
    """Model blocks for the files this message carries, sized to the chat model's context. None when there are none."""
    carried = run.get("attachments") or []
    if not carried:
        return None
    options = run.get("options") or {}
    try:
        tokens = context_tokens_for(options.get("model_provider"), cfg)
    except ModelProviderError:
        tokens = 8192
    # Roughly three characters a token, leaving room for sources, history, tools and the answer.
    budget = max(4000, min(400_000, tokens * 3 - 9000))
    try:
        return model_blocks(run["conversation_id"], [row["attachment_id"] for row in carried], cfg,
                            vision=bool(options.get("vision")), text_budget_chars=budget)
    except AttachmentError as exc:
        raise RunError(exc.status, exc.detail) from exc


def _phase_agent(run: dict[str, Any], cfg: Settings) -> bool:
    """One agent step: fold finished tool results in, ask the model, and turn its proposals into governed calls.

    The model never approves or runs anything. Proposals are requested with requested_by="model" and wait
    in the same approval gate as a typed command; Auto mode pre-approves only local read-only tools.
    """
    run_id = run["run_id"]
    options = run.get("options", {})
    question = run.get("question") or ""
    agent = dict(run.get("agent") or {})
    step = int(agent.get("step", 0))
    transcript = list(agent.get("transcript") or [])
    proposed_ids = list(agent.get("proposed_call_ids") or [])
    children_state = list(agent.get("children") or [])

    def leave(reason: str | None = None) -> bool:
        """Hand over to the plain answer step, which reports routing and retrieval problems in its own words."""
        def change(current: dict[str, Any]) -> None:
            current["agent"] = {**agent, "disabled": True, "disabled_reason": reason}
            current["agent_round"] = False
            current["phase"] = "answer"

        _update(run_id, cfg, change)
        return True

    pending = list(agent.get("pending") or [])
    if pending:
        by_id = {call["tool_call_id"]: call for call in _run_calls(run, cfg)}
        for item in pending:
            call = by_id.get(item["tool_call_id"])
            if call is None or call["status"] not in FINISHED_CALL_STATES:
                _update(run_id, cfg, lambda current: current.__setitem__("phase", "tools"))
                return True
        children = {child["delegate_call_id"]: child for child in agent.get("children") or []}
        for item in pending:
            call = by_id[item["tool_call_id"]]
            if _is_started_delegate(call) and (children.get(call["tool_call_id"]) or {}).get("status") in {None, "RUNNING"}:
                # The person allowed a subagent: it works its task before the chat's model sees any result.
                return _start_subagent(run, call, children.get(call["tool_call_id"]), cfg)
        for item in pending:
            call = by_id[item["tool_call_id"]]
            child = children.get(call["tool_call_id"]) if _is_started_delegate(call) else None
            transcript.append({"role": "tool", "call_id": item["id"], "name": item.get("name") or call["tool_name"],
                               "content": agent_loop.render_subagent_result(child) if child else agent_loop.render_tool_result(call)})
            _bind_cloned_repository(run, call, cfg)

    try:
        route = plan_model_route(
            task_type="conversation",
            preferred_provider=options.get("model_provider"),
            preferred_model=options.get("model_name"),
            allow_live=bool(options.get("allow_live")),
            require_offline=bool(options.get("require_offline")),
            system_offline=bool(options.get("system_offline")),
            cfg=cfg,
        )
    except (ModelRoutingError, ModelProviderError) as exc:
        return leave(getattr(exc, "status", type(exc).__name__))
    # The same consent and readiness rules as any answer: a remote model without allow_live never gets here.
    if route["status"] != "MODEL_ROUTE_READY" or not supports_tool_calls(route["selected_provider"]):
        return leave(route.get("selection_reason"))
    selected_spec = MODEL_PROVIDER_SPECS.get(route["selected_provider"])
    model_is_local = selected_spec is not None and selected_spec.locality == "local"
    conversation = get_conversation(run["conversation_id"], cfg) or {"turns": []}
    # The repository this chat is bound to; a model can use coding tools on it and on nothing else.
    repo = conversation.get("repo") or None
    # Connector tools the chat switched on; only ready connectors with a refreshed tool list contribute.
    connectors = mcp_agent_tools(list(options.get("connectors") or []), cfg)
    executed = [call for call in _run_calls(run, cfg) if call["status"] == "EXECUTED"]
    step_limit = agent_loop.max_steps(repo) * (MAX_EFFORT_STEP_MULTIPLIER if options.get("effort") == "max" else 1)
    context = agent_context(
        question,
        top_k=int(options.get("top_k", 5)),
        retrieval_strategy=str(options.get("retrieval_strategy") or "hybrid"),
        conversation_scope_id=run["conversation_id"],
        cfg=cfg,
    )
    if context["status"] != "AGENT_CONTEXT_OK":
        return leave(context["status"])
    exhausted = step >= step_limit
    messages = agent_loop.build_messages(
        question,
        retrieved_chunks=context["retrieved_chunks"],
        conversation_context=build_conversation_context(conversation),
        memory_context=context["memory_context"],
        transcript=transcript,
        budget_exhausted=exhausted,
        repo=repo,
        attachments=_run_attachments(run, cfg),
    )
    try:
        turn = generate_turn(
            messages,
            [] if exhausted else agent_loop.agent_tool_specs(repo, connectors),
            model_provider=route["selected_provider"],
            model_name=route["selected_model"],
            cfg=cfg,
        )
    except ModelProviderError as exc:
        _fail(run_id, exc.status, exc.detail, cfg)
        return False

    if not turn["tool_calls"] or exhausted:
        if not turn["text"]:
            _fail(run_id, "ERROR_AGENT_NO_ANSWER", "The model kept requesting actions and gave no answer within the step limit.", cfg)
            return False
        final = {
            "answer": turn["text"],
            "model_name": turn["model_name"],
            "model_usage": turn.get("model_usage"),
            "agent": {"steps": step, "tool_call_ids": proposed_ids, "tool_protocol": turn.get("tool_protocol")},
        }
        if children_state:  # recorded only when a subagent ran, so other traces keep their shape
            final["agent"]["subagents"] = _subagent_summary(children_state)

        def finish(current: dict[str, Any]) -> None:
            current["agent"] = {"step": step, "transcript": transcript, "pending": [], "proposed_call_ids": proposed_ids, "final": final,
                                "children": children_state}
            current["agent_round"] = False
            current["phase"] = "answer"

        _update(run_id, cfg, finish)
        return True

    transcript.append({"role": "assistant", "content": turn["text"], "tool_calls": [
        {"id": call["id"], "name": call["name"], "arguments": call["arguments"]} for call in turn["tool_calls"]]})
    new_pending, events = _govern_proposals(run, turn["tool_calls"], transcript, reason=f"proposed by the model, step {step + 1}",
                                            repo=repo, executed=executed, connectors=connectors, model_is_local=model_is_local, cfg=cfg)
    new_ids = [item["tool_call_id"] for item in new_pending]
    events.append(("agent_step", {"step": step + 1, "max_steps": step_limit, "proposed": len(turn["tool_calls"]),
                                  "requested": len(new_ids), "tool_protocol": turn.get("tool_protocol")}))

    def record_step(current: dict[str, Any]) -> None:
        current["agent"] = {"step": step + 1, "transcript": transcript, "pending": new_pending,
                            "proposed_call_ids": proposed_ids + new_ids, "children": children_state}
        current["state"] = "RUNNING"
        if new_ids:
            current["tool_call_ids"] = current["tool_call_ids"] + new_ids
            current["round_call_ids"] = new_ids
            current["round"] = current["round"] + 1
            current["agent_round"] = True
            current["phase"] = "tools"
        else:
            current["phase"] = "agent"  # every proposal was refused; the model is told and tries again

    _update(run_id, cfg, record_step, events)
    return True


def _govern_proposals(
    run: dict[str, Any],
    proposals: list[dict[str, Any]],
    transcript: list[dict[str, Any]],
    *,
    reason: str,
    repo: dict[str, Any] | None,
    executed: list[dict[str, Any]],
    connectors: list[dict[str, Any]],
    model_is_local: bool,
    cfg: Settings,
    subagent: int | None = None,
) -> tuple[list[dict[str, str]], list[tuple[str, dict[str, Any]]]]:
    """Turn a model's proposals (the chat's or a subagent's) into governed calls on this run.

    Refusals go back into `transcript` for the model to read. A subagent's proposals pass the same
    validation and the same approval gate as the chat model's; it cannot start another subagent.
    """
    run_id = run["run_id"]
    new_pending: list[dict[str, str]] = []
    events: list[tuple[str, dict[str, Any]]] = []
    delegates = sum(1 for call in _run_calls(run, cfg) if call["tool_name"] == "agent.delegate")
    for proposal in proposals:
        arguments, refusal = (None, proposal["error"]) if proposal.get("error") else agent_loop.validate_proposal(
            proposal["name"], proposal["arguments"], repo=repo, executed=executed, connectors=connectors, subagent=subagent is not None)
        if refusal is None and proposal["name"] == "agent.delegate":
            if delegates >= agent_loop.MAX_SUBAGENTS_PER_RUN:
                refusal = f"at most {agent_loop.MAX_SUBAGENTS_PER_RUN} subagents per message; continue with what you have."
            else:
                delegates += 1
        record = None
        if refusal is None:
            try:
                record = request_tool_call(agent_loop.governed_tool_name(proposal["name"], connectors), arguments, cfg=cfg, requested_by="model",
                                           reason=reason, run_id=run_id)["tool_call"]
            except ToolRuntimeError as exc:
                refusal = f"{exc.status}: {exc.detail}"
        if record is None:
            transcript.append({"role": "tool", "call_id": proposal["id"], "name": proposal["name"],
                               "content": agent_loop.refused_result(proposal["name"], str(refusal))})
            events.append(("warning", {"status": "WARN_AGENT_PROPOSAL_REFUSED", "category": "BLOCKED_ACTION",
                                       "detail": f"{str(proposal['name'])[:80]}: {refusal}"}))
            continue
        # A tool outside the fixed catalogue (a connector's, run through mcp.call) is always asked about.
        catalogued = agent_loop.AGENT_TOOLS.get(record["tool_name"])
        always_ask = catalogued is None or bool(catalogued.get("always_ask"))
        # Auto mode pre-approves local read-only tools only when the model itself runs on this machine. A remote
        # model would receive the tool's result, so local content reaching it needs the person's approval per call.
        if run["mode"] == "auto" and _auto_approvable(record["tool_name"]) and not always_ask and model_is_local:
            record = approve_tool_call(record["tool_call_id"], cfg=cfg, approved_by="policy:auto-local-read-only",
                                       expected_arguments_sha256=record["arguments_sha256"])["tool_call"]
        new_pending.append({"id": proposal["id"], "tool_call_id": record["tool_call_id"], "name": proposal["name"]})
        events.append(("tool_call", _call_view(record, subagent)))
    return new_pending, events


def _is_started_delegate(call: dict[str, Any]) -> bool:
    return call["tool_name"] == "agent.delegate" and call["status"] == "EXECUTED" \
        and (call.get("result") or {}).get("status") == "SUBAGENT_STARTED"


def _subagent_summary(children: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Provenance for the answer trace: which subagents ran and what they requested; never the task text."""
    return [{"child_id": child["child_id"], "n": child["n"], "delegate_call_id": child["delegate_call_id"],
             "task_sha256": hashlib.sha256(str(child.get("task") or "").encode("utf-8")).hexdigest(),
             "steps": child.get("step", 0), "tool_call_ids": list(child.get("proposed_call_ids") or []), "status": child.get("status")}
            for child in children]


def _start_subagent(run: dict[str, Any], call: dict[str, Any], child: dict[str, Any] | None, cfg: Settings) -> bool:
    """Make the subagent of an executed agent.delegate the run's active one (creating it the first time)."""
    children = list((run.get("agent") or {}).get("children") or [])
    events: list[tuple[str, dict[str, Any]]] = []
    if child is None:
        result = call.get("result") or {}
        task = str(result.get("task") or (call.get("arguments") or {}).get("task") or "")
        child = {"child_id": str(result.get("child_id") or call["tool_call_id"]), "n": len(children) + 1,
                 "delegate_call_id": call["tool_call_id"], "task": task, "step": 0, "transcript": [], "pending": [],
                 "proposed_call_ids": [], "status": "RUNNING", "answer": None}
        children.append(child)
        events.append(("subagent", {"child_id": child["child_id"], "n": child["n"], "status": "STARTED",
                                    "delegate_call_id": call["tool_call_id"], "task_preview": task[:300]}))

    def change(current: dict[str, Any]) -> None:
        current["agent"] = {**(current.get("agent") or {}), "children": children, "active_child": child["child_id"]}
        current["state"] = "RUNNING"
        current["phase"] = "subagent"

    _update(run["run_id"], cfg, change, events)
    return True


def _end_subagent(run: dict[str, Any], child: dict[str, Any], status: str, answer: str, cfg: Settings,
                  events: list[tuple[str, dict[str, Any]]] | None = None) -> bool:
    done = {**child, "status": status, "answer": answer, "pending": []}

    def change(current: dict[str, Any]) -> None:
        agent = dict(current.get("agent") or {})
        agent["children"] = [done if row["child_id"] == child["child_id"] else row for row in agent.get("children") or []]
        agent["active_child"] = None
        current["agent"] = agent
        current["state"] = "RUNNING"
        current["phase"] = "agent"  # the chat's model now reads the subagent's answer

    _update(run["run_id"], cfg, change, (events or []) + [("subagent", {
        "child_id": child["child_id"], "n": child["n"], "status": status, "steps": done.get("step", 0),
        "tool_call_ids": list(done.get("proposed_call_ids") or []), "answer_preview": answer[:600]})])
    return True


def _phase_subagent(run: dict[str, Any], cfg: Settings) -> bool:
    """One subagent step, inside the parent run: the same route, the same tools (but agent.delegate), the same gate.

    The subagent sees only its task and its own tool results. Its proposals become calls on this run, so their
    approval cards appear in the chat like any other. When it answers, the chat's model gets that answer as the
    agent.delegate result, fenced as untrusted data.
    """
    run_id = run["run_id"]
    options = run.get("options", {})
    agent = run.get("agent") or {}
    child = next((row for row in agent.get("children") or [] if row["child_id"] == agent.get("active_child")), None)
    if child is None or child.get("status") != "RUNNING":
        _update(run_id, cfg, lambda current: current.__setitem__("phase", "agent"))
        return True
    child = dict(child)
    step = int(child.get("step", 0))
    transcript = list(child.get("transcript") or [])
    pending = list(child.get("pending") or [])
    if pending:
        by_id = {call["tool_call_id"]: call for call in _run_calls(run, cfg)}
        if any((by_id.get(item["tool_call_id"]) or {}).get("status") not in FINISHED_CALL_STATES for item in pending):
            _update(run_id, cfg, lambda current: current.__setitem__("phase", "tools"))
            return True
        for item in pending:
            call = by_id[item["tool_call_id"]]
            transcript.append({"role": "tool", "call_id": item["id"], "name": item.get("name") or call["tool_name"],
                               "content": agent_loop.render_tool_result(call)})
            _bind_cloned_repository(run, call, cfg)
        child["transcript"], child["pending"] = transcript, []
    try:
        route = plan_model_route(
            task_type="conversation",
            preferred_provider=options.get("model_provider"),
            preferred_model=options.get("model_name"),
            allow_live=bool(options.get("allow_live")),
            require_offline=bool(options.get("require_offline")),
            system_offline=bool(options.get("system_offline")),
            cfg=cfg,
        )
    except (ModelRoutingError, ModelProviderError) as exc:
        return _end_subagent(run, child, "STOPPED", f"The subagent could not reach its model: {getattr(exc, 'status', type(exc).__name__)}.", cfg)
    if route["status"] != "MODEL_ROUTE_READY" or not supports_tool_calls(route["selected_provider"]):
        return _end_subagent(run, child, "STOPPED", f"The subagent could not reach its model: {route.get('selection_reason')}.", cfg)
    selected_spec = MODEL_PROVIDER_SPECS.get(route["selected_provider"])
    model_is_local = selected_spec is not None and selected_spec.locality == "local"
    conversation = get_conversation(run["conversation_id"], cfg) or {"turns": []}
    repo = conversation.get("repo") or None
    connectors = mcp_agent_tools(list(options.get("connectors") or []), cfg)
    executed = [call for call in _run_calls(run, cfg) if call["status"] == "EXECUTED"]
    exhausted = step >= agent_loop.MAX_SUBAGENT_STEPS
    messages = agent_loop.build_subagent_messages(child["task"], transcript=transcript, budget_exhausted=exhausted, repo=repo)
    try:
        turn = generate_turn(
            messages,
            [] if exhausted else agent_loop.agent_tool_specs(repo, connectors, subagent=True),
            model_provider=route["selected_provider"],
            model_name=route["selected_model"],
            cfg=cfg,
        )
    except ModelProviderError as exc:
        # The chat's model is told the subagent failed and decides what to do; the run goes on.
        return _end_subagent(run, child, "STOPPED", f"The subagent's model failed: {exc.status}.", cfg)
    if not turn["tool_calls"] or exhausted:
        if turn["text"]:
            return _end_subagent(run, child, "FINISHED", turn["text"], cfg)
        return _end_subagent(run, child, "STOPPED", "The subagent gave no answer within its step limit.", cfg)

    transcript.append({"role": "assistant", "content": turn["text"], "tool_calls": [
        {"id": call["id"], "name": call["name"], "arguments": call["arguments"]} for call in turn["tool_calls"]]})
    new_pending, events = _govern_proposals(run, turn["tool_calls"], transcript, reason=f"proposed by subagent {child['n']}, step {step + 1}",
                                            repo=repo, executed=executed, connectors=connectors, model_is_local=model_is_local,
                                            cfg=cfg, subagent=int(child["n"]))
    new_ids = [item["tool_call_id"] for item in new_pending]
    child.update(step=step + 1, transcript=transcript, pending=new_pending,
                 proposed_call_ids=list(child.get("proposed_call_ids") or []) + new_ids)
    events.append(("subagent", {"child_id": child["child_id"], "n": child["n"], "status": "STEP", "step": step + 1,
                                "max_steps": agent_loop.MAX_SUBAGENT_STEPS, "proposed": len(turn["tool_calls"]),
                                "requested": len(new_ids), "tool_call_ids": new_ids}))

    def record_step(current: dict[str, Any]) -> None:
        current_agent = dict(current.get("agent") or {})
        current_agent["children"] = [child if row["child_id"] == child["child_id"] else row for row in current_agent.get("children") or []]
        current["agent"] = current_agent
        current["state"] = "RUNNING"
        if new_ids:
            current["tool_call_ids"] = current["tool_call_ids"] + new_ids
            current["round_call_ids"] = new_ids
            current["round"] = current["round"] + 1
            current["agent_round"] = True
            current["phase"] = "tools"
        # else every proposal was refused; the phase stays "subagent" and it tries again

    _update(run_id, cfg, record_step, events)
    return True


def _phase_answer(run: dict[str, Any], cfg: Settings) -> None:
    run_id = run["run_id"]
    question = run.get("question") or ""
    calls = _run_calls(run, cfg)
    ledger = [{"tool_call_id": call["tool_call_id"], "tool_name": call["tool_name"], "status": call["status"]} for call in calls]
    if not question:
        summary = summarize_tool_calls(calls)
        text = f"Completed {summary['by_status'].get('EXECUTED', 0)} of {summary['total']} actions."
        _complete(run_id, cfg, outcome="ACTIONS_COMPLETED", assistant_text=text, action_ledger=ledger)
        return
    options = run.get("options", {})
    conversation = get_conversation(run["conversation_id"], cfg) or {"turns": []}

    def stream_delta(text: str) -> None:
        # Live token streaming from providers that support it (TGT-002 STREAM RESULTS).
        _emit_only(run_id, cfg, "text_delta", {"text": text, "live": True})

    try:
        trace = answer_question(
            question,
            top_k=int(options.get("top_k", 5)),
            retrieval_strategy=str(options.get("retrieval_strategy") or "hybrid"),
            model_provider=options.get("model_provider"),
            model_name=options.get("model_name"),
            allow_mock_fallback=bool(options.get("allow_mock_fallback")),
            allow_live=bool(options.get("allow_live")),
            require_offline=bool(options.get("require_offline")),
            system_offline=bool(options.get("system_offline")),
            conversation_context=build_conversation_context(conversation),
            conversation_scope_id=run["conversation_id"],
            cfg=cfg,
            on_text_delta=stream_delta,
            # Chat replies even when no source matches; the turn is then marked as using no sources.
            allow_ungrounded=True,
            answer_override=(run.get("agent") or {}).get("final"),
            attachments=_run_attachments(run, cfg),
        )
    except (ModelProviderError, ModelRoutingError, ValueError) as exc:
        status = getattr(exc, "status", None) or str(exc)
        _fail(run_id, status, getattr(exc, "detail", str(exc)), cfg)
        return
    if "answer" not in trace:
        status = str(trace.get("status") or "ERROR_ANSWER_UNAVAILABLE")
        detail = trace.get("detail") or ", ".join(str(item) for item in trace.get("warnings") or [])
        _fail(run_id, status, str(detail or STATUS_DETAILS.get(status, "")), cfg)
        return
    try:
        trace["context_usage"] = build_context_usage_status(
            conversation,
            model_provider=trace.get("model_provider"),
            model_name=trace.get("model_name"),
            run_mode=run.get("mode"),
            answer_trace=trace,
        )
    except ContextUsageError as exc:
        _fail(run_id, exc.status, exc.detail, cfg)
        return
    events: list[tuple[str, dict[str, Any]]] = [
        ("retrieval", {"strategy": trace.get("retrieval_strategy"), "retrieved_chunk_ids": trace.get("retrieved_chunk_ids", []),
                       "source_ids": trace.get("source_ids", []), "grounding": trace.get("grounding") or "SOURCES"}),
        # What this answer used besides sources: saved memory (kept across chats until the person turns it off or
        # deletes it) and earlier messages of this chat (used only here, never saved as memory). Identifiers and
        # counts only; memory content stays in the Memory workspace.
        ("context", {
            "conversation_context_turn_count": int(trace.get("conversation_context_turn_count") or 0),
            "memory_context_count": int(trace.get("memory_context_count") or 0),
            "memory_scope_counts": dict(trace.get("memory_scope_counts") or {}),
            "memory_ids": [str(item) for item in trace.get("memory_ids") or []],
        }),
    ]
    answer = str(trace["answer"])
    if not trace.get("answer_streamed"):
        for start in range(0, len(answer), TEXT_DELTA_CHARS):
            events.append(("text_delta", {"text": answer[start:start + TEXT_DELTA_CHARS], "live": False}))
    for record in trace.get("cited_chunks", []):
        events.append(("citation", {key: record.get(key) for key in (
            "citation_order", "retrieval_rank", "chunk_id", "source_id", "text_snippet", "score", "source_format",
            "source_url", "snapshot_id", "retrieval_utc", "trust")}))
    for kind, path in sorted((trace.get("export_paths") or {}).items()):
        events.append(("artifact", {"artifact_id": stable_id("art", trace["run_id"], kind), "artifact_type": "EXPORT",
                                    "logical_identity": f"answer_trace:{trace['run_id']}:{kind}", "source_path_or_uri": path}))
    for flag in trace.get("validation_flags", []):
        if str(flag).startswith("ERROR_") or str(flag).startswith("WARN"):
            events.append(("warning", {"status": flag, "category": classify_error(flag)}))
    conflicts = narration_conflicts(answer, calls)
    if conflicts:
        # MOB-F15: the answer claims an action the call records do not show as executed; the records win.
        events.append(("warning", {
            "status": NARRATION_WARNING,
            "category": classify_error(NARRATION_WARNING),
            "detail": "The answer describes actions that the call records do not show as done: "
                      + ", ".join(sorted({item["claim"].lower().replace("_", " ") for item in conflicts})) + ".",
            "conflicts": conflicts,
        }))
    events.extend(_next_vector_events(run_id, answer, trace, calls, prompt=run["prompt"]))
    with _Tx(cfg) as conn:
        for event_type, data in events:
            _emit(conn, run_id, event_type, data)
    _complete(run_id, cfg, outcome="ANSWERED", answer_trace=trace, action_ledger=ledger)


def _next_vector_events(
    run_id: str, answer: str, trace: dict[str, Any], calls: list[dict[str, Any]], *, prompt: str | None = None
) -> list[tuple[str, dict[str, Any]]]:
    """A proposal when the answer closes with a valid NEXT VECTOR block; a warning when it closes with a bad one."""
    network_tools = [
        call["tool_name"] for call in calls
        if call["status"] == "EXECUTED" and getattr(TOOL_REGISTRY.get(call["tool_name"]), "network", "none") != "none"
    ]
    try:
        proposal, status = propose_next_vector(
            answer,
            work_run_id=run_id,
            answer_run_id=trace.get("run_id"),
            model_provider=trace.get("model_provider"),
            model_name=trace.get("model_name"),
            validation_flags=[str(flag) for flag in trace.get("validation_flags", [])],
            network_tools=network_tools,
            prompt=prompt,
        )
    except Exception:  # noqa: BLE001 - the answer is finished; an optional proposal must never fail its run
        proposal, status = None, "NEXT_VECTOR_REJECTED_INTERNAL_ERROR"
    if proposal is not None:
        return [("next_vector", proposal)]
    if status in {NEXT_VECTOR_ABSENT, NEXT_VECTOR_ECHO}:
        return []
    blocked = status.endswith(("SLASH_COMMAND", "CONTROL_CHARACTERS", "DIRECTIVE", "PLUGIN_MENTION"))
    return [("warning", {"status": "WARN_NEXT_VECTOR_NOT_OFFERED", "category": "BLOCKED_ACTION" if blocked else "INPUT_INVALID", "detail": status})]


def _complete(
    run_id: str,
    cfg: Settings,
    *,
    outcome: str,
    assistant_text: str | None = None,
    answer_trace: dict[str, Any] | None = None,
    action_ledger: list[dict[str, Any]] | None = None,
) -> None:
    run = get_run(run_id, cfg)
    now = utc_now()
    user_turn = {"turn_id": stable_id("turn", run["conversation_id"], "user", run_id, length=12), "role": "user",
                 "content": run["prompt"], "created_at": run["created_at"], "status": "USER_MESSAGE", "work_run_id": run_id}
    if run.get("attachments"):
        user_turn["attachments"] = [reference_block(row) for row in run["attachments"]]
    if answer_trace is not None:
        assistant_turn = {
            "turn_id": stable_id("turn", run["conversation_id"], "assistant", run_id, length=12),
            "role": "assistant",
            "content": answer_trace.get("answer", ""),
            "created_at": now,
            "status": answer_trace.get("citation_status") or "DONE",
            "run_id": answer_trace.get("run_id"),
            "work_run_id": run_id,
            "retrieval_strategy": answer_trace.get("retrieval_strategy"),
            "cited_chunk_ids": answer_trace.get("cited_chunk_ids", []),
            "source_ids": answer_trace.get("source_ids", []),
            "validation_flags": answer_trace.get("validation_flags", []),
            "answer_trace": answer_trace,
        }
    else:
        assistant_turn = {"turn_id": stable_id("turn", run["conversation_id"], "assistant", run_id, length=12), "role": "assistant",
                          "content": assistant_text or "", "created_at": now, "status": outcome, "work_run_id": run_id}
    append_turns(run["conversation_id"], [user_turn, assistant_turn], cfg, title_hint=run["prompt"])
    final = {
        "outcome": outcome,
        "action_ledger": action_ledger or [],
        "citation_status": (answer_trace or {}).get("citation_status"),
        "answer_run_id": (answer_trace or {}).get("run_id"),
        "assistant_turn_id": assistant_turn["turn_id"],
        "context_usage": (answer_trace or {}).get("context_usage"),
    }

    def change(current: dict[str, Any]) -> None:
        current["state"] = "COMPLETED"
        current["phase"] = "done"
        current["outcome"] = outcome
        current["finished_at"] = now
        current["answer_run_id"] = final["answer_run_id"]
        current["context_usage"] = final["context_usage"]

    _update(run_id, cfg, change, [("final", final)])


# --- projections --------------------------------------------------------------------


def run_envelope(run_id: str, cfg: Settings = settings) -> dict[str, Any]:
    """Typed envelope for one run; tool parts come from call records, not narration (F08, F15)."""
    run = get_run(run_id, cfg)
    events = list_run_events(run_id, cfg=cfg, limit=5000)
    parts: list[dict[str, Any]] = [make_text_part(run["prompt"])]
    for call in _run_calls(run, cfg):
        parts.append({**make_tool_call_part(call), "arguments_sha256": call.get("arguments_sha256"), "retry_of": call.get("retry_of")})
        if call["status"] in {"EXECUTED", "FAILED", "DENIED", "CANCELLED", "INTERRUPTED"}:
            parts.append({**make_tool_result_part(call), "error_category": classify_error((call.get("result") or {}).get("status"))
                          if call["status"] != "EXECUTED" else None})
    if run.get("pending_interaction_id"):
        interaction = get_interaction(run["pending_interaction_id"], cfg)
        if interaction is not None:
            parts.append(make_question_part(interaction))
    answer = "".join(event["data"].get("text", "") for event in events if event["type"] == "text_delta")
    if answer:
        parts.append(make_text_part(answer))
    for event in events:
        if event["type"] == "artifact":
            parts.append(make_artifact_part(event["data"]))
    parts.append(make_task_receipt_part({"task_id": run_id, "status": run["state"], "summary": summarize_run(run, cfg)}))
    return build_response_envelope(run_id, parts)


def stream_run_events(
    run_id: str,
    after_seq: int,
    cfg: Settings = settings,
    *,
    poll_seconds: float = 0.25,
    heartbeat_seconds: float = 10.0,
    max_seconds: float = 1800.0,
) -> Iterator[str]:
    """Server-sent events: replays from after_seq, then follows until the run is terminal."""
    last = after_seq
    started = time.monotonic()
    last_beat = started
    while True:
        generation = _COMMIT_GENERATION[0]
        # Read state before events: a run already terminal at this read has committed every event,
        # so ending on an empty read can never drop events written between the two reads.
        run = get_run(run_id, cfg)
        events = list_run_events(run_id, after_seq=last, cfg=cfg)
        for event in events:
            last = event["seq"]
            yield f"id: {event['seq']}\nevent: {event['type']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
        if run["state"] in TERMINAL_STATES and not events:
            yield f"event: end\ndata: {json.dumps({'run_id': run_id, 'state': run['state'], 'last_seq': last})}\n\n"
            return
        now = time.monotonic()
        if now - started > max_seconds:
            yield f"event: timeout\ndata: {json.dumps({'run_id': run_id, 'last_seq': last})}\n\n"
            return
        if now - last_beat > heartbeat_seconds:
            last_beat = now
            yield ": keep-alive\n\n"
        if not events:
            with _EVENTS_COMMITTED:
                _EVENTS_COMMITTED.wait_for(lambda seen=generation: _COMMIT_GENERATION[0] != seen, timeout=poll_seconds)


def _read_run_and_events(run_id: str, after_seq: int, cfg: Settings) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    # Same order as the sync stream: state first, then events (see stream_run_events).
    run = get_run(run_id, cfg)
    return run, list_run_events(run_id, after_seq=after_seq, cfg=cfg)


async def astream_run_events(
    run_id: str,
    after_seq: int,
    cfg: Settings = settings,
    *,
    poll_seconds: float = 0.25,
    heartbeat_seconds: float = 10.0,
    max_seconds: float = 1800.0,
) -> AsyncIterator[str]:
    """Async twin of stream_run_events with byte-identical output.

    Reads run in a worker thread only for the read itself; between reads the stream waits on the
    event loop, so an open stream holds no thread and many streams cannot starve sync endpoints.
    """
    import anyio.to_thread

    last = after_seq
    started = time.monotonic()
    last_beat = started
    waiter = _AsyncCommitWaiter()
    try:
        while True:
            waiter.event.clear()
            generation = _COMMIT_GENERATION[0]
            run, events = await anyio.to_thread.run_sync(_read_run_and_events, run_id, last, cfg)
            for event in events:
                last = event["seq"]
                yield f"id: {event['seq']}\nevent: {event['type']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
            if run["state"] in TERMINAL_STATES and not events:
                yield f"event: end\ndata: {json.dumps({'run_id': run_id, 'state': run['state'], 'last_seq': last})}\n\n"
                return
            now = time.monotonic()
            if now - started > max_seconds:
                yield f"event: timeout\ndata: {json.dumps({'run_id': run_id, 'last_seq': last})}\n\n"
                return
            if now - last_beat > heartbeat_seconds:
                last_beat = now
                yield ": keep-alive\n\n"
            if not events and _COMMIT_GENERATION[0] == generation:
                await waiter.wait(poll_seconds)
    finally:
        waiter.close()
